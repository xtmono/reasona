"""Parse and validate a reasona-plan/dev-ralf-style plan document into PR units.

Ports `dev-ralf/tools/parse_plan.py`'s PR-unit extraction. Until PR 6
(docs/plans/01-native-agent-provider.md) this module also compiled a
the former framework-schema `plan.yaml` (one stage per PR unit, a plan-wide `cli:`
adapter, no per-step override) -- that responsibility is gone along with
the dispatcher that consumed it (`reasona.agent.dispatch` reads a
`ResolvedModel` and a prompt string directly; there is no intermediate file
format for it to read). What remains here -- manifest parsing, unit
filtering, profile-conflict validation, acceptance-file writing -- is what
every other stage of this pipeline still depends on.

The develop -> review -> fix -> recheck loop was never pre-declared here
either way -- it is driven at runtime by `reasona.cycle_gate.evaluate()`
inside `reasona.pr_cycle`, which dispatches follow-up work as findings
demand.
"""

from __future__ import annotations

import bisect
import fnmatch
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from reasona import ledger
from reasona.acceptance import AcceptanceCriterion, parse_criteria
from reasona.model_config import ResolvedModel

_PR_HEADING_RE = re.compile(r"^## PR (?P<index>[\w.]+):\s*(?P<title>.+)$", re.MULTILINE)
_DEPENDS_RE = re.compile(r"^depends_on:\s*(.+)$", re.MULTILINE)
_FILES_TOKEN_RE = re.compile(
    r"(?:crates|src|docs|agent|config|tests|examples|scripts|\.github)/[\w./-]+"
    r"\.(?:rs|md|toml|yaml|yml|json|sh|py)"
)
_FRONTMATTER_RE = re.compile(r"\A---\s*\n(?P<body>.*?)\n---\s*(?:\n|\Z)", re.DOTALL)

@dataclass
class PRUnit:
    index: str
    title: str
    depends_on: list[str] = field(default_factory=list)
    files: list[str] = field(default_factory=list)
    section: str = ""
    unit_type: str | None = None
    profile: str | None = None
    acceptance: list[AcceptanceCriterion] = field(default_factory=list)
    #: A file outside `files` -> the removed doc targets its lines keep
    #: citing as a record (`doc_move_check.check_diff()`'s `kept`).
    kept_references: dict[str, list[str]] = field(default_factory=dict)
    #: The `[shared: <key>]` sections the manifest's `shared:` names, key ->
    #: text from the heading to the next top-level heading, in declared order.
    shared: dict[str, str] = field(default_factory=dict)


#: How a doc reference's target starts: `§N`, `#anchor`, `「heading」`.
_TARGET_PREFIXES = ("§", "#", "「")


def _kept_references(raw) -> tuple[dict[str, list[str]], list[str]]:
    """A manifest entry's `kept_references:` and what is wrong with it.
    Each target is written as the doc-move finding prints it after
    `[gone: `, so a declaration names exactly the targets it keeps."""
    if raw is None:
        return {}, []
    if not isinstance(raw, dict):
        return {}, ["kept_references must map a file to a list of targets"]
    kept, errors = {}, []
    for path, targets in raw.items():
        targets = [str(t).strip() for t in (targets if isinstance(targets, list) else [targets])]
        bad = [t for t in targets if not t.startswith(_TARGET_PREFIXES)]
        if bad or not targets:
            errors.append(
                f"kept_references `{path}`: each target is `§N`, `#anchor` or `「heading」`, "
                f"got {bad or 'none'}"
            )
            continue
        kept[str(path).strip()] = targets
    return kept, errors


#: What makes a `files:` entry a glob rather than a path.
_GLOB_CHARS = "*?[{"


def covers(path: str, declared: list[str]) -> bool:
    """Whether a unit's `files:` entries cover `path`: the path itself, a
    directory above it (`crates/x/src/`), or a glob matching it."""
    for entry in declared:
        if path == entry:
            return True
        if any(c in entry for c in _GLOB_CHARS):
            if fnmatch.fnmatch(path, entry):
                return True
        elif not Path(entry).suffix and path.startswith(entry.rstrip("/") + "/"):
            return True
    return False


#: Extensions that make a changed path source -- a docs or config file is
#: not (dev-ralf `scope_report.py`'s SOURCE_EXT).
_SOURCE_EXT = (
    ".rs", ".py", ".go", ".ts", ".tsx", ".js", ".java", ".kt", ".rb",
    ".c", ".cc", ".cpp", ".h", ".hpp", ".cs", ".swift", ".scala",
)


def is_source(entry: str, root: Path | None) -> bool:
    """Whether a `files:` entry may hold source. A directory or a glob
    naming no extension counts: the files under it are unknown here
    (`crates/x/src/`, `crates/x/**`). An extensionless entry the target
    repository `root` holds as a file does not (`Makefile`, `.gitignore`);
    one it does not hold yet may be a directory a unit creates, and so
    may any entry when there is no `root` to consult."""
    suffix = Path(entry.rstrip("/")).suffix.lower()
    if suffix:
        return suffix in _SOURCE_EXT

    if root is None or entry.endswith("/") or any(c in entry for c in _GLOB_CHARS):
        return True
    return not (root / entry).is_file()


def overlap(a: list[str], b: list[str], *, exempt: tuple[str, ...] = ()) -> set[str]:
    """The entries two `files:` lists share: the same entry, or the
    narrower of two where one covers the other (`crates/x/src/` and
    `crates/x/src/lib.rs` share `crates/x/src/lib.rs`).

    An entry `exempt` covers (`run_plan.shared_source_exempt`) is never
    shared: `crates/x/tests/it/main.rs` under `*/tests/it/main.rs`, where
    every unit adding a test appends its own `mod` line. A directory
    holding it still is -- it holds other files too."""
    shared = set()
    for x in a:
        for y in b:
            if x == y or covers(x, [y]):
                shared.add(x)
            elif covers(y, [x]):
                shared.add(y)
    return {p for p in shared if not covers(p, list(exempt))}


class PlanError(ValueError):
    """A plan defect worth refusing to compile.

    Raised only for conditions a human must fix in the plan document
    (malformed acceptance criteria, a manifest/prose mismatch). Anything
    recoverable is a warning instead -- see `compile_to_legacy_plan`'s
    `warnings` return path.
    """


def _parse_manifest(plan_text: str) -> tuple[dict | None, str]:
    """Split a leading YAML frontmatter manifest from the prose body.

    Returns `(manifest_or_None, body)`. A malformed frontmatter block is
    treated as absent rather than fatal, so a plan that merely opens with a
    `---` horizontal rule still parses through the prose fallback.
    """
    m = _FRONTMATTER_RE.match(plan_text)
    if not m:
        return None, plan_text
    try:
        data = yaml.safe_load(m.group("body"))
    except yaml.YAMLError:
        return None, plan_text
    if not isinstance(data, dict) or not isinstance(data.get("pr_units"), list):
        return None, plan_text
    return data, plan_text[m.end():]


_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")


def fenced_lines(lines: Sequence[str]) -> list[bool]:
    """True for every line that opens, closes or sits inside a fenced code
    block -- a `# ...`/`## PR <n>:` line that is only an EXAMPLE of markdown
    inside one must not be mistaken by a scan for the real H1, a
    real PR section or the heading that ends one.

    A fence still open at the last line is a DIFFERENT case, not this one:
    it was never legitimately closed, so the mask is rolled back to `False`
    from its opening line on -- the same fence that would otherwise mark
    every remaining line, `## PR <n>:` headings included, as an example
    inside it. Without the rollback, one dangling fence anywhere in the
    background prose hides the real first PR heading from
    `plan_doc._extract_h1_and_background()`'s own scan, and "the prose between the
    H1 and the first `## PR` heading" silently grows to swallow the rest of
    the document."""
    mask = [False] * len(lines)
    fence: str | None = None
    fence_start = -1
    for i, line in enumerate(lines):
        m = _FENCE_RE.match(line)
        if fence is not None:
            mask[i] = True
            if m and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence):
                fence = None
            continue
        if m:
            fence = m.group(1)
            fence_start = i
            mask[i] = True
    if fence is not None:
        for i in range(fence_start, len(lines)):
            mask[i] = False
    return mask



#: Every key a `pr_units` entry may carry, as `parse_manifest_units()` reads
#: them. A plan names them in prose as manifest vocabulary, not as code.
MANIFEST_ENTRY_KEYS = frozenset(
    {"index", "title", "type", "profile", "depends_on", "files", "acceptance", "kept_references", "shared"}
)

#: A top-level heading that rules several units: `## Doc move rules [shared: docs-move]`.
_SHARED_HEADING_RE = re.compile(r"\[shared:\s*(?P<key>[A-Za-z0-9][\w.-]*)\s*\]\s*$")


def _top_headings(text: str) -> list[int]:
    """The offset of every `## ` line in `text` outside a code fence."""
    offsets: list[int] = []
    at = 0
    lines = text.splitlines(keepends=True)
    for line, fenced in zip(lines, fenced_lines(lines)):
        if line.startswith("## ") and not fenced:
            offsets.append(at)
        at += len(line)
    return offsets


def _section_end(headings: list[int], start: int, length: int) -> int:
    """Where a PR section whose heading ends at `start` ends: the next
    top-level heading of any kind, so the last unit does not run on through
    `## Open decisions (human)` (project-e plan 65-3), or the end of the text."""
    i = bisect.bisect_right(headings, start)
    return headings[i] if i < len(headings) else length


def pr_sections(text: str) -> list[tuple[re.Match, int]]:
    """Every top-level `## PR <n>:` heading in `text`, with the offset its
    section ends at (`_section_end()`). The one reading of a PR section's
    bounds, for `run-plan` and `refine-plan` alike: a fenced `## PR 1:
    example` quoted by another unit would otherwise add a unit, or replace
    unit 1's own section."""
    headings = _top_headings(text)
    starts = set(headings)
    return [
        (m, _section_end(headings, m.end(), len(text)))
        for m in _PR_HEADING_RE.finditer(text) if m.start() in starts
    ]


def _shared_sections(body: str) -> tuple[dict[str, str], list[str]]:
    """Every top-level `[shared: <key>]` section by key, and each key that
    heads more than one. A PR heading is never a shared section."""
    headings = _top_headings(body)
    sections: dict[str, str] = {}
    repeated: list[str] = []
    for start in headings:
        text = body[start:_section_end(headings, start + 1, len(body))].strip()
        heading = text.split("\n", 1)[0]
        m = _SHARED_HEADING_RE.search(heading)
        if m is None or _PR_HEADING_RE.match(heading):
            continue
        key = m.group("key")
        if key in sections:
            repeated.append(key)
            continue
        sections[key] = text
    return sections, repeated


def _shared_of(index: str, raw, sections: dict[str, str]) -> tuple[dict[str, str], list[str]]:
    """A manifest entry's `shared:` resolved against `sections`, and what is
    wrong with it."""
    if raw is None:
        return {}, []
    if not isinstance(raw, list):
        return {}, [f"PR {index}: shared must be a list of section keys"]
    shared, errors = {}, []
    for key in (str(k).strip() for k in raw):
        if key not in sections:
            errors.append(f"PR {index}: shared `{key}` names no `## ... [shared: {key}]` section")
            continue
        shared[key] = sections[key]
    return shared, errors


def shared_problems(plan_text: str) -> tuple[list[str], list[str]]:
    """`(errors, unused)` for the plan's shared sections: the
    `parse_manifest_units()` errors about them, and the keys of the sections
    no unit declares -- legal, but their rules reach no prompt."""
    manifest, body = _parse_manifest(plan_text)
    if manifest is None:
        return [], []
    sections, repeated = _shared_sections(body)
    errors = [f"shared key `{k}` heads more than one section" for k in repeated]
    declared: set[str] = set()
    for raw in manifest["pr_units"]:
        if not isinstance(raw, dict):
            continue
        shared, shared_errors = _shared_of(str(raw.get("index", "")).strip(), raw.get("shared"), sections)
        errors += shared_errors
        declared |= set(shared)
    return errors, [k for k in sections if k not in declared]


def _sections_by_index(body: str) -> dict[str, str]:
    return {m.group("index"): body[m.end():end].strip() for m, end in pr_sections(body)}


def parse_manifest_units(plan_text: str) -> tuple[list[PRUnit], list[str]]:
    """Manifest-driven extraction -- the authoritative path when a plan
    carries YAML frontmatter.

    dev-ralf's plan format already declares the manifest "authoritative;
    the scheduler parses ONLY this for structure", but reasona had
    implemented only the prose fallback. Adding the manifest path here is
    also what makes `acceptance:` expressible at all: it is structured data,
    and the prose fallback has nowhere to put it.

    Returns `(units, errors)`. Errors describe plan defects; the caller
    decides whether to refuse.
    """
    manifest, body = _parse_manifest(plan_text)
    if manifest is None:
        return [], []

    sections = _sections_by_index(body)
    shared_sections, repeated = _shared_sections(body)
    units: list[PRUnit] = []
    errors: list[str] = [f"shared key `{k}` heads more than one section" for k in repeated]
    for raw in manifest["pr_units"]:
        if not isinstance(raw, dict):
            errors.append("pr_units entry is not a mapping")
            continue
        index = str(raw.get("index", "")).strip()
        if not index:
            errors.append("pr_units entry has no index")
            continue
        criteria, ac_errors = parse_criteria(raw.get("acceptance"), default_timeout_s=None)
        errors.extend(f"PR {index}: {e}" for e in ac_errors)
        kept, kept_errors = _kept_references(raw.get("kept_references"))
        errors.extend(f"PR {index}: {e}" for e in kept_errors)
        shared, shared_errors = _shared_of(index, raw.get("shared"), shared_sections)
        errors.extend(shared_errors)
        depends_on = [str(d).strip() for d in (raw.get("depends_on") or []) if str(d).strip()]
        files = [str(f).strip() for f in (raw.get("files") or []) if str(f).strip()]
        if index not in sections:
            # The 1:1 manifest<->prose invariant the plan format states.
            # A manifest entry with no section means the PR was declared but
            # never specified, and the dev agent would receive an empty brief.
            errors.append(f"PR {index}: manifest entry has no matching '## PR {index}:' section")
        units.append(
            PRUnit(
                index=index,
                title=str(raw.get("title", "")).strip() or f"PR {index}",
                depends_on=depends_on,
                files=files,
                section=sections.get(index, ""),
                unit_type=str(raw["type"]).strip() if raw.get("type") else None,
                profile=str(raw["profile"]).strip() if raw.get("profile") else None,
                acceptance=criteria,
                kept_references=kept,
                shared=shared,
            )
        )
    return units, errors


def parse_plan_units(plan_text: str) -> list[PRUnit]:
    """Manifest first, prose fallback second.

    A plan carrying YAML frontmatter is parsed from it (authoritative, and
    the only path that can carry `acceptance:`); a plan without one falls
    back to `## PR <n>:` heading extraction, the same fallback spec
    dev-ralf documents. Errors from the manifest path are dropped here --
    `parse_manifest_units()` is the entry point for callers that want to
    act on them.
    """
    units, _ = parse_manifest_units(plan_text)
    if units:
        return units

    units: list[PRUnit] = []
    for m, end in pr_sections(plan_text):
        section = plan_text[m.end():end]

        depends_match = _DEPENDS_RE.search(section)
        depends_on = []
        if depends_match:
            raw = depends_match.group(1).strip()
            if raw.lower() != "none":
                depends_on = [d.strip() for d in raw.split(",") if d.strip()]

        files = sorted(set(_FILES_TOKEN_RE.findall(section)))

        units.append(
            PRUnit(
                index=m.group("index"),
                title=m.group("title").strip(),
                depends_on=depends_on,
                files=files,
                section=section.strip(),
            )
        )
    if not units:
        # No PR markers -- single PR, matches dev-ralf's documented fallback.
        units.append(PRUnit(index="1", title="single unit", section=plan_text.strip()))
    return units


def _stage_name(pr_index: str) -> str:
    return f"pr-{pr_index}"


def acceptance_path(workdir: str | Path, stage_name: str, *, plan_name: str) -> Path:
    """`<workdir>/.reasona/log/dev/<plan>/<stage>/acceptance.json` -- this
    unit's run directory, beside its `ledger.json` (`ledger.unit_dir()`).

    `workdir` is the REPOSITORY checkout, never the unit's own worktree.
    The file used to live in the worktree, where `.reasona/` is gitignored:
    an agent could rewrite the criteria the ship gate runs and the edit
    appeared in no diff, so no reviewer ever saw it. The run directory sits
    outside every unit worktree, which is also where the gate's own
    `cycles.jsonl` record has to go for the same reason -- the worktree is
    deleted the moment the unit merges."""
    return ledger.unit_dir(workdir, plan_name, stage_name) / "acceptance.json"


def _criterion_entry(c: AcceptanceCriterion) -> dict:
    """One criterion as the gate file stores it. `timeout_s` only when the
    plan declared one: the gate fills an absent key from the operator's
    `acceptance_timeout_s`, and a written fallback would outrank it."""
    entry = {"id": c.id, "cmd": c.cmd, "expect": c.expect, "pattern": c.pattern}
    if c.timeout_s is not None:
        entry["timeout_s"] = c.timeout_s
    return entry


def _write_acceptance_file(
    workdir: Path, stage_name: str, criteria: list[AcceptanceCriterion], plan_name: str,
) -> None:
    """Write a unit's criteria, or REMOVE a stale file when it now has none.

    A unit with no declared criteria writes nothing at all -- an empty file
    and an absent one would mean the same thing to the gate, and creating
    `.reasona/` for a plan that declared nothing is a surprising side
    effect. The removal branch matters more than it looks: criteria deleted
    from a plan must stop being enforced, and a lingering file from a
    previous compile would keep gating on a contract the plan no longer
    states.
    """
    path = acceptance_path(workdir, stage_name, plan_name=plan_name)
    if not criteria:
        if path.is_file():
            path.unlink()
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "stage_name": stage_name,
                "criteria": [_criterion_entry(c) for c in criteria],
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )


def compile_plan_units(
    plan_text: str,
    *,
    # Accepted for call-site compatibility with the pre-PR-6 signature
    # (`compile_to_legacy_plan`) and otherwise unused: `plan_name`/
    # `description` named the compiled plan.yaml's own top-level fields,
    # which no longer exist; `dev_role`/`dev_model`/`dev_flag`/
    # `write_legacy_yaml`/`policy_flags` drove the stage/step/`cli:`
    # construction and the `legacy.yaml` bootstrap+sync, both removed by
    # this PR (docs/plans/01-native-agent-provider.md PR 6). PR 9 drops
    # these once every caller has stopped passing them.
    plan_name: str | None = None,
    description: str | None = None,
    dev_role: str | None = None,
    dev_model: ResolvedModel | None = None,
    dev_flag: str | None = None,
    workdir: str | Path | None = None,
    write_legacy_yaml: bool = False,
    policy_flags: dict[str, str] | None = None,
    write_acceptance: bool = True,
    strict_plan: bool = True,
    validate_profiles: bool = True,
    only_index: str | None = None,
    profile_cfg_workdir: str | Path | None = None,
) -> list[PRUnit]:
    """Parse, filter, and validate a plan document -- return its PR units.

    This is what remains of `compile_to_legacy_plan()` once the
    responsibilities that produced a `plan.yaml` are gone (PR 6): stage/step
    construction, the plan-wide `cli:` adapter field, and the
    `legacy.yaml` bootstrap/sync. What is left is manifest parsing, unit
    filtering (`only_index`), profile-conflict validation, and acceptance-
    file writing -- the parts every other stage of this pipeline still
    depends on. `del dev_role, dev_model, dev_flag, write_legacy_yaml,
    policy_flags, plan_name, description` would be accurate but these stay
    as accepted-and-ignored parameters rather than being removed outright,
    for the same reason `pr_cycle.run_role()`'s now-dead `scope` stayed
    (PR 9 already dropped that function's `port` the same way it drops
    these): multiple call sites across this migration pass the old kwargs,
    and forcing every one to drop them in the same change that also swaps
    what this function returns would make unrelated PRs race on one shared
    signature.

    `only_index`, when given, returns ONLY that one PR unit (as a
    single-element list). `reasona.orchestrate` uses this to validate
    and dispatch each unit's cycle-0 into that unit's own git worktree, one
    unit at a time, in the dependency order it already enforces at the
    Python level.

    `workdir` is the TARGET repository this plan runs against -- never
    reasona's own install location. Defaults to `Path.cwd()`. It is
    also where a compiled unit's acceptance file gets written
    (`write_acceptance`). A run writes each unit's own into that unit's
    worktree instead, where `ship_gate` reads it back
    (`orchestrate._process_unit()`).

    `profile_cfg_workdir`, when given, is used ONLY for `validate_profiles`'s
    `dev-profile`/`dev-profile-map` lookup, instead of `workdir` -- a unit's
    own worktree carries no `.reasona/reasona.yml` (§3.58); a caller
    resolving one unit's profile from inside that worktree
    (`orchestrate.dispatch_unit_cycle0()`) passes the real top-level repo
    here instead. Defaults to `workdir` for every other caller,
    which already IS the top-level repo.
    """
    workdir = Path(workdir) if workdir is not None else Path.cwd()
    profile_cfg_workdir = Path(profile_cfg_workdir) if profile_cfg_workdir is not None else workdir

    manifest_units, manifest_errors = parse_manifest_units(plan_text)
    if manifest_errors and strict_plan:
        raise PlanError(
            "plan has "
            + str(len(manifest_errors))
            + " defect(s):\n  - "
            + "\n  - ".join(manifest_errors)
        )
    units = manifest_units or parse_plan_units(plan_text)

    if only_index is not None:
        units = [u for u in units if u.index == only_index]
        if not units:
            raise PlanError(f"only_index {only_index!r} does not match any PR unit in this plan")

    # Resolve every unit's profile now, at compile time, rather than at
    # dispatch. A unit whose files span two profiles is a plan defect, and a
    # plan defect should surface while the author still has the plan open --
    # not an hour into a run when `pr_cycle` reaches that stage.
    if validate_profiles:
        from reasona import config_file
        from reasona.prompt_profile import ProfileConflict, resolve_unit_profile

        project_cfg = config_file.load_project(profile_cfg_workdir)
        global_cfg = config_file.load_global()
        conflicts: list[str] = []
        for u in units:
            try:
                resolve_unit_profile(
                    files=u.files, unit_profile=u.profile, unit_index=u.index,
                    project_cfg=project_cfg, global_cfg=global_cfg,
                )
            except ProfileConflict as exc:
                conflicts.append(str(exc))
        if conflicts:
            raise PlanError("\n\n".join(conflicts))

    # Acceptance criteria are consumed by the DRIVER before merge, not by
    # any orchestration engine's janitor (see reasona/acceptance.py on
    # why), so they are written beside the other `.reasona/` runtime
    # artifacts rather than embedded in a plan step.
    # No plan name, no run directory to write into: the caller is parsing
    # the document rather than preparing a run (the gate then reports "no
    # criteria declared", the same as for a plan that declares none).
    if write_acceptance and plan_name:
        for u in units:
            _write_acceptance_file(workdir, _stage_name(u.index), u.acceptance, plan_name)

    return units
