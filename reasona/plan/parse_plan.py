"""Deterministic plan parser — port of plan-ralf's `tools/parse_plan.py`.

Parses the strict standard plan format `reference/plan-format.md` pins: a
YAML frontmatter `pr_units` manifest + per-PR `## PR <index>: <title>`
sections. Gives `check_plan`/`orchestrate` the PR DAG without an LLM call —
this module is an ordinary pure function, zero tokens.

A plan without a parseable frontmatter manifest is reported as
`has_manifest: false` rather than raised as an error — `orchestrate.setup()`
treats that as a hard blocker (SKILL.md: "Draft has no PRs and no
discernible intent"), not a parser bug.
"""

from __future__ import annotations

from reasona.plan_compile import pr_sections


def _fallback(path: str, reason: str) -> dict:
    return {"has_manifest": False, "plan_file": path, "reason": reason}


def parse(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        lines = f.readlines()

    if not lines or lines[0].strip() != "---":
        return _fallback(path, "no frontmatter")
    end = next((i for i in range(1, len(lines)) if lines[i].strip() == "---"), None)
    if end is None:
        return _fallback(path, "unterminated frontmatter")

    try:
        import yaml
    except ImportError:
        return _fallback(path, "yaml unavailable")
    try:
        meta = yaml.safe_load("".join(lines[1:end])) or {}
    except yaml.YAMLError as e:
        return _fallback(path, f"yaml parse error: {e}")

    units_raw = meta.get("pr_units")
    if not isinstance(units_raw, list) or not units_raw:
        return _fallback(path, "no pr_units in frontmatter")

    # Map each PR index -> its `## PR <index>:` section range (1-based, file-absolute),
    # bounded the way `run-plan` bounds it (`plan_compile.pr_sections()`).
    body = lines[end + 1 :]
    off = end + 1
    text = "".join(body)
    sections: dict[str, list[int]] = {}
    for m, sec_end in pr_sections(text):
        last = len(body) if sec_end == len(text) else text.count("\n", 0, sec_end)
        sections.setdefault(m.group("index"), [off + text.count("\n", 0, m.start()) + 1, off + last])

    units = []
    for u in units_raw:
        if not isinstance(u, dict):
            continue
        idx = str(u.get("index", "")).strip()
        deps = u.get("depends_on") or []
        deps = deps if isinstance(deps, list) else [deps]
        files = u.get("files") or []
        files = files if isinstance(files, list) else [files]
        acceptance = u.get("acceptance") or []
        acceptance = acceptance if isinstance(acceptance, list) else []
        shared = u.get("shared") or []
        shared = shared if isinstance(shared, list) else []
        units.append(
            {
                "pr_index": idx,
                "pr_title": str(u.get("title", "")).strip(),
                "pr_type": str(u.get("type", "")).strip(),
                "pr_depends_on": [str(d).strip() for d in deps if str(d).strip()],
                "pr_files": [str(x).strip() for x in files if str(x).strip()],
                "pr_acceptance": acceptance,
                "pr_shared": [str(k).strip() for k in shared if str(k).strip()],
                "section_lines": sections.get(idx),
            }
        )

    return {
        "has_manifest": True,
        "plan_file": path,
        "index_family": str(meta.get("index_family", "arabic")).strip(),
        "pr_units": units,
    }
