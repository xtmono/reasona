"""Deterministic format-structure validator — port of plan-ralf's `tools/check_plan.py`.

Zero-LLM structural checks against `reference/plan-format.md`:
  1. YAML frontmatter manifest present (plan / index_family / pr_units).
  2. manifest `pr_units` <-> `## PR <index>: <title>` prose sections are 1:1
     in BOTH directions; per-unit title matches the heading exactly.
  3. titles <= 60 chars, no trailing period, non-empty.
  4. single `index_family`; indices unique.
  5. `depends_on` references only existing intra-plan indices; no self-loop;
     the graph is acyclic.
  6. each PR section carries Items (`- [ ]`) / Design / Tests / Rollback,
     and none of the four is an empty header.
  7. `files` entries are repo-relative (no absolute path / `..` parent
     escape).
  8. no unit lists the same `files`, `depends_on` or `shared` entry twice: a
     second copy changes nothing downstream, but a later edit fixes one copy
     and leaves the other stale.
  9. every `shared` key names one `## ... [shared: <key>]` section
     (`plan_compile.shared_problems()`); a shared section no unit declares
     is an advisory.

Alongside `violations` (which set the verdict) the report carries
`advisories` and a `dag` block. Advisories NEVER fail a plan — they name
shapes that are legal but cost the downstream pipeline (reasona)
parallelism (an implicit-serialization file overlap, an edge over a shared
doc or config alone) or
ship-stage wall-clock (a single PR unit spanning too many crates), so
`orchestrate`'s consolidate/dev-fix pass gets a pre-computed candidate
list instead of re-deriving it by judgment.
`dag` reports the parallel-wave decomposition and one longest chain —
`report.py`'s "PR execution order" reads this instead of recomputing it.

Structure only: the repository is consulted solely when a `root` is
passed, to tell an extensionless file from a directory in the shared-file
advisories. Markdown lint is a separate, repo-scoped concern handled by
`format_gate.gate()`.
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path

from reasona.plan import finding_key
from reasona.plan_compile import is_source, overlap, shared_problems
from reasona.plan.parse_plan import parse

_SECTION_MARKERS = {
    "Items": re.compile(r"\*\*Items\*\*"),
    "Design": re.compile(r"\*\*Design"),
    "Tests": re.compile(r"\*\*Tests"),
    "Rollback": re.compile(r"\*\*Rollback"),
}
_CHECKBOX = re.compile(r"-\s+\[\s?\]")

# One PR unit's own blast radius: how many distinct Rust crates its `files`
# touch. Any path not under `crates/` (docs, config, a non-Rust project)
# contributes nothing, so this advisory only ever fires for the Rust-
# workspace layout `plan-format.md`'s own `files:` examples use.
_CRATE_OF = re.compile(r"^(crates/[^/]+)/")
# Below this, a PR spanning a few crates is still an ordinary coherent
# change (a shared type plus its call sites). At or above it, `final_audit`
# re-verifies the WHOLE cross-cutting diff every round it runs -- a unit
# this wide (target-repo plan 52 PR 6: four crates, several
# ~1-2h rounds) can run the ship stage for many hours before it converges.
# 3 is a nudge, not a hard cap -- see the advisory text.
_BLAST_RADIUS_CRATE_THRESHOLD = 3

# Sharers of one source file before it gets a line of its own; two are
# already one pair line.
_SERIAL_SPAN_THRESHOLD = 3

# `## Open decisions (human)` -- a NON-PR section (the `## PR <n>:` 1:1
# check never sees it). Its entries are the substrate of the
# escalation-drop. Two tags split the two roles a single `[key: ...]` used
# to carry: `[key: <slug>]` is the entry's NAME (a short kebab-case slug),
# and -- on an `escalated: <reason>` entry only -- `[sig: <signature>]` is
# the orchestrator's own matcher, copied verbatim onto its own continuation
# line. `escalated:`/`[sig: ...]` are ANCHORED to a line of their own
# (indentation required, an optional `-` bullet marker, then the tag) so an
# entry that merely QUOTES either word in its prose is not classified as an
# escalation -- the same shape `open_decisions._DECIDED_LINE` already uses
# for `decided:`.
_OD_HEADING = re.compile(r"^##\s+Open decisions\s*\(human\)\s*$", re.I)
_OD_ENTRY = re.compile(r"^-\s+\S")
_KEY_TAG = re.compile(r"\[key:\s*[^\]]+\]")
_KEY_VALUE = re.compile(r"\[key:\s*([^\]]+)\]")
_SIG_TAG = re.compile(r"^\s+(?:-\s+)?\[sig:\s*([^\]]+)\]", re.M)
_ESCALATED = re.compile(r"^\s+(?:-\s+)?escalated:\s*(.*)$", re.I | re.M)
_DECIDED = re.compile(r"\bdecided:\s*\S", re.I)
_OD_TABLE_ROW = re.compile(r"^\|.*\|\s*$")
_KEBAB_SLUG = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
# A signature key (`finding_key.signature()`) is `scope|` plus up to 10
# tokens joined with `-` -- a `[key: ...]` copied from one instead of named
# fresh reads as a `|` (no slug carries one) or a segment count well past
# what a human names something in one sitting. 6 is generous against every
# real slug in this project's own plans (`legacy-signature-keys`,
# `observability-followup-owner`: 3 segments each) while still catching a
# dumped signature's dozen-token tail (61-dev's report: project-e plan 61).
_KEY_SEGMENT_CAP = 6


def _bad_key_shape(value: str) -> bool:
    if "|" in value:
        return True
    if not _KEBAB_SLUG.match(value):
        return True
    return value.count("-") + 1 > _KEY_SEGMENT_CAP


def _open_decisions(lines: list[str]) -> dict:
    """Parse the Open-decisions section: entry count, key tags, escalated
    signatures.

    An entry is a column-0 `- ` bullet; it owns the blank/indented lines
    that follow. A column-0 line that is NOT a bullet ends the entry and
    belongs to no entry.

    `escalated_keys` holds the STAMPED `[sig: ...]` VALUE (schema field and
    key, still framed) of every entry that is both anchored-`escalated:`
    and carries a signature under the CURRENT schema
    (`finding_key.unstamp_key()` -- read from `finding_key.KEY_SCHEMA`
    rather than spelled a second time here) -- never the entry's
    `[key: ...]` name. `orchestrate._plan_escalated_keys()` is the one that
    actually unstamps these into the bare keys escalation drop compares;
    this function only decides which values are USABLE. An anchored-
    `escalated:` entry with no `[sig: ...]`, OR one whose value fails
    `unstamp_key()` (a foreign schema, or no schema at all -- every
    signature written before this schema existed), contributes nothing
    here; both are reported through `advisories` instead (never
    `violations` -- the run continues, `dev` is the audience, see
    `orchestrate._advisory_findings()`), because a stale or missing
    signature is not a plan-format defect, only something dev cannot fix by
    editing prose -- it clears itself the next time the finding re-escalates.
    """
    start = None
    for i, ln in enumerate(lines):
        if _OD_HEADING.match(ln.strip()):
            start = i + 1
            break
    if start is None:
        return {"present": False, "entries": 0, "keys": [], "escalated_keys": [],
                 "decided": 0, "undecided": [], "violations": [], "advisories": []}

    end = len(lines)
    for j in range(start, len(lines)):
        if lines[j].startswith("## "):
            end = j
            break

    blocks: list[list[str]] = []
    cur: list[str] | None = None
    for ln in lines[start:end]:
        if _OD_ENTRY.match(ln):
            if cur is not None:
                blocks.append(cur)
            cur = [ln]
        elif cur is not None and (not ln.strip() or ln.startswith(("  ", "\t"))):
            cur.append(ln)
        elif cur is not None:
            blocks.append(cur)
            cur = None
    if cur is not None:
        blocks.append(cur)

    # Column-0 table rows are not entries and never attach to one. A table
    # INDENTED under an entry is fine -- it is that entry's continuation.
    table_rows = sum(1 for ln in lines[start:end] if _OD_TABLE_ROW.match(ln))

    v: list[str] = []
    adv: list[str] = []
    keys: list[str] = []
    escalated_keys: list[str] = []
    decided = 0
    undecided: list[str] = []
    if table_rows:
        v.append(
            f"Open decisions: {table_rows} markdown table row(s) at column 0 -- a "
            "table is NOT an entry, so every decision written as one is invisible "
            "to this gate and to reasona's Open Decisions Gate. Rewrite each "
            "decision as a column-0 `-` bullet carrying `[key: ...]` and "
            "`decided: <choice>` (indent a table two spaces to keep it as an "
            "entry's continuation)"
        )
    for blk in blocks:
        text = "\n".join(blk)
        m = _KEY_TAG.search(text)
        if not m:
            v.append(
                f"Open decisions: entry {blk[0].strip()[:48]!r} carries no "
                "`[key: ...]` tag -- its name, cited from PR prose and by an "
                "escalated entry's own `[sig: ...]`"
            )
        else:
            keys.append(m.group(0))
            key_value = _KEY_VALUE.search(text).group(1).strip()
            if _bad_key_shape(key_value):
                adv.append(
                    f"Open decisions: entry {blk[0].strip()[:48]!r}'s `[key: ...]` value "
                    f"{key_value!r} does not look like a short kebab-case slug -- PLAN-FORMAT "
                    "names this shape so a human skimming Open decisions can tell what an "
                    "entry is about without re-reading its prose; the orchestrator's own "
                    "matching key belongs in `[sig: ...]`, verbatim, never here"
                )
        if m and _ESCALATED.search(text):
            sig_m = _SIG_TAG.search(text)
            if not sig_m:
                adv.append(
                    f"Open decisions: escalated entry {blk[0].strip()[:48]!r} carries no "
                    "`[sig: ...]` tag -- its escalation drop is lost until one is added"
                )
            elif finding_key.unstamp_key(sig_m.group(1).strip()) is None:
                adv.append(
                    f"Open decisions: escalated entry {blk[0].strip()[:48]!r} carries a `[sig: ...]` "
                    "tag written under a different key schema (or none at all) -- its escalation "
                    "drop is lost until it re-escalates under the current schema"
                )
            else:
                escalated_keys.append(sig_m.group(1).strip())
        if _DECIDED.search(text):
            decided += 1
        else:
            undecided.append(text)
    return {"present": True, "entries": len(blocks),
             "keys": keys, "escalated_keys": escalated_keys,
             "decided": decided, "undecided": undecided, "violations": v, "advisories": adv}


def _headings(path: str) -> list[tuple[str, str]]:
    """Every `## PR <index>: <title>` heading in file order -> (index, title)."""
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            m = re.match(r"^##\s+PR\s+(?P<idx>\S+):\s*(?P<title>.+?)\s*$", line)
            if m:
                out.append((m.group("idx"), m.group("title")))
    return out


def _subsection_bodies(body: str) -> dict[str, str]:
    """Split a `## PR <n>:` section into its four required subsections.

    A marker line opens a subsection and the NEXT marker line closes it, so
    the returned text is what actually sits under each header.
    """
    lines = body.splitlines()
    opens: list[tuple[int, str, int]] = []
    for i, ln in enumerate(lines):
        for name, pat in _SECTION_MARKERS.items():
            m = pat.search(ln)
            if not m:
                continue
            bold = re.match(r"\*\*.*?\*\*", ln[m.start():])
            opens.append((i, name, m.start() + bold.end() if bold else m.end()))
            break
    out: dict[str, str] = {}
    for j, (i, name, col) in enumerate(opens):
        end = opens[j + 1][0] if j + 1 < len(opens) else len(lines)
        chunk = [lines[i][col:]] + lines[i + 1 : end]
        out.setdefault(name, "\n".join(chunk))
    return out


def _reachable(graph: dict[str, list[str]]) -> dict[str, set[str]]:
    """Transitive closure -- `i` -> every index reachable from it via depends_on."""
    memo: dict[str, set[str]] = {}

    def walk(n: str, seen: set[str]) -> set[str]:
        if n in memo:
            return memo[n]
        if n in seen:
            return set()
        seen.add(n)
        acc: set[str] = set()
        for m in graph.get(n, []):
            if m in graph:
                acc.add(m)
                acc |= walk(m, seen)
        seen.discard(n)
        memo[n] = acc
        return acc

    return {n: walk(n, set()) for n in graph}


def _waves(graph: dict[str, list[str]]) -> list[list[str]]:
    """Kahn levelling -- wave k holds every PR whose predecessors all sit below k."""
    depth: dict[str, int] = {}
    remaining = dict(graph)
    while remaining:
        ready = [n for n, deps in remaining.items() if all(d in depth or d not in graph for d in deps)]
        if not ready:
            break
        for n in ready:
            depth[n] = max([depth[d] + 1 for d in remaining[n] if d in depth] or [0])
            remaining.pop(n)
    if not depth:
        return []
    out: list[list[str]] = [[] for _ in range(max(depth.values()) + 1)]
    for n, d in depth.items():
        out[d].append(n)
    return [sorted(w) for w in out]


def _longest_chain(graph: dict[str, list[str]]) -> list[str]:
    """One longest depends_on chain, deepest-first order reversed to run order."""
    memo: dict[str, list[str]] = {}

    def walk(n: str, seen: set[str]) -> list[str]:
        if n in memo:
            return memo[n]
        if n in seen:
            return []
        seen.add(n)
        best: list[str] = []
        for d in graph.get(n, []):
            if d in graph:
                cand = walk(d, seen)
                if len(cand) > len(best):
                    best = cand
        seen.discard(n)
        memo[n] = best + [n]
        return memo[n]

    chains = [walk(n, set()) for n in graph]
    return max(chains, key=len) if chains else []


def _serial_spans(
    graph: dict[str, list[str]], files_of: dict[str, list[str]], root: Path | None,
) -> list[str]:
    """One line per source file whose sharers outnumber the longest
    depends_on chain.

    The pair lines name each pair; this names the file, because run-plan
    runs its sharers one at a time, and when there are more of them than
    the longest chain, that one file sets the critical path (project-d
    plan 06: one helper across ten label PRs, a span of 10 against a chain
    of 6). A sharer count is used, not connectivity: a foundation PR every
    sharer depends_on joins them into one connected component.
    """
    sharers: dict[str, set[str]] = {}
    for a, b in itertools.combinations(files_of, 2):
        for p in overlap(files_of[a], files_of[b]):
            if is_source(p, root):
                sharers.setdefault(p, set()).update((a, b))

    chain = len(_longest_chain(graph))
    order = {idx: k for k, idx in enumerate(files_of)}
    spans = [
        (path, sorted(prs, key=order.__getitem__))
        for path, prs in sharers.items()
        if len(prs) >= _SERIAL_SPAN_THRESHOLD and len(prs) > chain
    ]

    spans.sort(key=lambda s: (-len(s[1]), s[0]))
    return [
        f"`{path}` is declared by {len(prs)} PRs {prs} -- "
        f"run-plan runs them one at a time, a serial span of {len(prs)} PRs against a longest "
        f"depends_on chain of {chain}; if they belong to independent groups, move every edit of "
        f"`{path}` into one foundation PR the others depend_on"
        for path, prs in spans
    ]


def _has_cycle(graph: dict[str, list[str]]) -> bool:
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {n: WHITE for n in graph}

    def visit(n: str) -> bool:
        color[n] = GRAY
        for m in graph.get(n, []):
            if m not in color:
                continue
            if color[m] == GRAY:
                return True
            if color[m] == WHITE and visit(m):
                return True
        color[n] = BLACK
        return False

    return any(color[n] == WHITE and visit(n) for n in graph)


def _repeated(entries: list[str]) -> list[str]:
    """Each entry listed more than once, in first-seen order."""
    seen: set[str] = set()
    out: list[str] = []
    for e in entries:
        if e in seen and e not in out:
            out.append(e)
        seen.add(e)
    return out


#: `plan 29 §PR 4`: another plan's unit, cited by number. Only the first
#: index of a list (`§PR 6·17`) is read.
_PLAN_CITATION = re.compile(r"\bplan\s+(\d+(?:-\d+)*)\s*§\s*PR\s*(\d+)", re.I)
_PR_SECTION = re.compile(r"^## PR \S+:", re.M)


def stale_plan_citations(path: str) -> list[str]:
    """Each `plan N §PR M` the plan at `path` cites that the plans beside it
    cannot back: no plan N there, or plan N has no `## PR M:` section. A
    plan with no `## PR` sections at all is an older format and is not
    judged.

    A plan runs long after it is written, and the plans it cites are split,
    trimmed and renumbered meanwhile (project-e plans 28 and 35 cited plan 29
    §PR 4 and §PR 5; plan 29 has PR 1 and 2). Measured 2026-10-10: 7 of
    333 citations across project-e, project-d and reasona were stale."""
    here = Path(path)
    text = here.read_text(encoding="utf-8")
    out: list[str] = []
    for plan, pr in sorted(set(_PLAN_CITATION.findall(text)), key=lambda c: (c[0], int(c[1]))):
        cited = [f for f in sorted(here.parent.glob(f"{plan}-*.md")) if re.match(rf"{re.escape(plan)}-(?!\d)", f.name)]
        if not cited:
            out.append(f"plan {plan} §PR {pr} is cited, but no plan {plan} is in this directory")
            continue
        bodies = [f.read_text(encoding="utf-8", errors="ignore") for f in cited]
        if not any(_PR_SECTION.search(b) for b in bodies):
            continue
        if not any(re.search(rf"^## PR {pr}:", b, re.M) for b in bodies):
            out.append(f"plan {plan} §PR {pr} is cited, but {cited[0].name} has no `## PR {pr}:` section")
    return out


def check(path: str, root: Path | None = None) -> dict:
    """The structure report for the plan at `path`. `root` is the target
    repository its `files:` entries are judged against for the shared-file
    advisories (`is_source()`); with none, an extensionless entry counts
    as source."""
    v: list[str] = []
    d = parse(path)

    if not d.get("has_manifest"):
        return {"verdict": "FAIL", "violations": [
            "no YAML frontmatter manifest (plan-format.md requires plan/index_family/pr_units)"]}

    if not d.get("index_family"):
        v.append("frontmatter missing `index_family`")

    units = d.get("pr_units") or []
    if not units:
        v.append("manifest `pr_units` is empty")

    manifest_idx = [u["pr_index"] for u in units]
    if len(manifest_idx) != len(set(manifest_idx)):
        dup = [i for i in manifest_idx if manifest_idx.count(i) > 1]
        v.append(f"duplicate manifest indices: {sorted(set(dup))}")

    headings = _headings(path)
    head_idx = [h[0] for h in headings]
    head_title = dict(headings)
    man_title = {u["pr_index"]: (u.get("pr_title") or "") for u in units}

    only_manifest = [i for i in manifest_idx if i not in head_idx]
    only_heading = [i for i in head_idx if i not in manifest_idx]
    if only_manifest:
        v.append(f"manifest units with no `## PR <index>:` section: {only_manifest}")
    if only_heading:
        v.append(f"`## PR <index>:` sections with no manifest entry: {only_heading}")
    if len(head_idx) != len(set(head_idx)):
        v.append("duplicate `## PR <index>:` headings")

    for i in manifest_idx:
        if i in head_title and man_title.get(i, "") != head_title[i]:
            v.append(f"PR {i}: manifest title != heading title ({man_title.get(i)!r} vs {head_title[i]!r})")

    for u in units:
        t = (u.get("pr_title") or "").strip()
        idx = u["pr_index"]
        if not t:
            v.append(f"PR {idx}: empty title")
        if len(t) > 60:
            v.append(f"PR {idx}: title >60 chars ({len(t)})")
        if t.endswith("."):
            v.append(f"PR {idx}: title has trailing period")

    for u in units:
        for p in (u.get("pr_files") or []):
            if p.startswith("/") or p.startswith("~") or ".." in p.split("/"):
                v.append(f"PR {u['pr_index']}: files entry not repo-relative: {p!r}")

    for u in units:
        for field in ("files", "depends_on", "shared"):
            dup = _repeated(u.get(f"pr_{field}") or [])
            if dup:
                v.append(f"PR {u['pr_index']}: duplicate {field} entries: {dup}")

    idx_set = set(manifest_idx)
    graph: dict[str, list[str]] = {}
    for u in units:
        i = u["pr_index"]
        deps = u.get("pr_depends_on") or []
        graph[i] = list(deps)
        for dep in deps:
            if dep == i:
                v.append(f"PR {i}: depends_on itself")
            elif dep not in idx_set:
                v.append(f"PR {i}: depends_on `{dep}` not an intra-plan index")
    if _has_cycle(graph):
        v.append("depends_on graph has a cycle")

    try:
        text = open(path, encoding="utf-8").read()
    except OSError as e:
        return {"verdict": "FAIL", "violations": [f"cannot read file: {e}"]}
    lines = text.splitlines()
    shared_errors, unused_shared = shared_problems(text)
    v.extend(shared_errors)
    for u in units:
        sl = u.get("section_lines")
        if not sl:
            continue
        start, end = sl
        body = "\n".join(lines[start - 1 : end])
        for name, pat in _SECTION_MARKERS.items():
            if not pat.search(body):
                v.append(f"PR {u['pr_index']}: missing **{name}** subsection")
        if not _CHECKBOX.search(body):
            v.append(f"PR {u['pr_index']}: Items has no `- [ ]` checklist entry")
        for name, text in _subsection_bodies(body).items():
            if not text.strip():
                v.append(f"PR {u['pr_index']}: **{name}** subsection is empty")

    od = _open_decisions(lines)
    v.extend(od.pop("violations"))

    adv: list[str] = list(od.pop("advisories", []))
    adv += [
        f"shared section `{key}` is declared by no unit -- its rules reach no prompt; "
        "list the key in the `shared:` of every unit it rules"
        for key in unused_shared
    ]
    files_of = {u["pr_index"]: list(u.get("pr_files") or []) for u in units}
    reach = _reachable(graph)
    for a, b in itertools.combinations(sorted(idx_set), 2):
        if b in reach.get(a, set()) or a in reach.get(b, set()):
            continue
        shared = overlap(files_of.get(a, []), files_of.get(b, []))
        src = {p for p in shared if is_source(p, root)}
        other = shared - src
        if src:
            adv.append(
                f"PR {a} and PR {b} share source {sorted(src)} with no depends_on "
                "edge either way -- reasona serializes them implicitly; re-scope "
                "the file boundary to run them concurrently, and declare an edge "
                "only if one must land first"
            )
        elif other:
            adv.append(
                f"PR {a} and PR {b} share non-source {sorted(other)} -- they run "
                "CONCURRENTLY (the implicit rule covers source paths only); if one "
                "must land first, declare a depends_on edge"
            )

    if not _has_cycle(graph):
        adv.extend(_serial_spans(graph, files_of, root))

    # An edge over shared files, none of them source: run-plan reconciles a
    # shared doc or config when the later PR merges, so the edge only costs
    # a parallel wave unless the later PR needs what the earlier one adds.
    for b in sorted(graph):
        for a in sorted(set(graph[b])):
            shared = overlap(files_of.get(a, []), files_of.get(b, []))
            if shared and not any(is_source(p, root) for p in shared):
                adv.append(
                    f"PR {b} depends_on {a} shares only non-source {sorted(shared)} -- "
                    "run-plan reconciles a shared doc or config at merge; drop the edge "
                    f"unless PR {b} needs something PR {a} adds"
                )

    for idx, files in files_of.items():
        crates = {m.group(1) for p in files if (m := _CRATE_OF.match(p))}
        if len(crates) >= _BLAST_RADIUS_CRATE_THRESHOLD:
            adv.append(
                f"PR {idx} touches {len(crates)} crates ({sorted(crates)}) -- a cross-cutting "
                "change this wide costs the final-phase audit loop disproportionately (each "
                "round re-verifies the whole diff); consider whether it can split along crate "
                "boundaries"
            )

    waves = [] if _has_cycle(graph) else _waves(graph)
    dag = {
        "waves": waves,
        "wave_count": len(waves),
        "max_width": max((len(w) for w in waves), default=0),
        "longest_chain": [] if _has_cycle(graph) else _longest_chain(graph),
    }

    adv += stale_plan_citations(path)

    return {
        "verdict": "PASS" if not v else "FAIL",
        "violations": v,
        "advisories": adv,
        "dag": dag,
        "pr_count": len(units),
        "index_family": d.get("index_family"),
        "open_decisions": od,
    }
