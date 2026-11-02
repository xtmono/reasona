"""`reasona make-prd` -- port of target-dev-plugins' `/make-prd` skill: an
EXISTING free-form PRD, already decomposed into PRs, rewritten into the
strict format `reference/plan-format.md` pins. Every PR is preserved --
nothing is decomposed, merged or invented. `refine-plan` authors a plan;
this command only reformats one.

The LLM absorbs the source's shape; everything after that is deterministic.
One dev dispatch writes the reformatted file(s) into a staging directory and
reports how many PRs the source has (`BASELINE:`) and what it wrote
(`FILES:`). Each file must then parse (`parse_plan`), pass `format_gate`,
and the unit total must equal the baseline -- a mismatch is a PR dropped,
duplicated or invented, the only source-to-output check a free-form source
allows. A failure goes back to the dev with its violations, up to
`refine_plan.format_fixes` times. Only a file that passed every check reaches
`--out`, and never over an existing one.

The dispatch runs in the operator's own checkout, because it reads the
repository's conventions, and may write only its staging directory. A
change anywhere else fails the run and is NOT reverted:
`worktree_guard.enforce()` reverts with `git reset --hard`, which in an
operator's checkout would take their uncommitted work with it. The check
reads `HEAD` and `git status`, so a further edit to a file that was already
dirty goes unseen.
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from reasona import config_file, run_artifacts, worktree
from reasona.agent import worktree_guard
from reasona.plan import format_gate, model_config, orchestrate, parse_plan, prompt_profile, roles

#: `cycles_log`'s stage for this command's dispatches, and their label.
STAGE_NAME = "make-prd"

#: Where the dispatch writes, under this run's log directory.
STAGING = "staging"

#: The command's own state, which the repository check ignores.
_STATE_PREFIX = ".reasona"


@dataclass
class MakePrdResult:
    passed: bool
    reason: str = ""
    #: (path, PR units, dependency levels) per file delivered.
    written: list[tuple[Path, int, int]] = field(default_factory=list)
    #: `format_gate.advisories()` per delivered file that has any: shown
    #: for the operator to act on before refine-plan, never applied.
    advisories: dict[Path, list[str]] = field(default_factory=dict)

    def render(self) -> str:
        if not self.passed:
            return f"make-prd: FAIL -- {self.reason}"
        lines = ["make-prd: PASS"]
        for path, units, waves in self.written:
            lines.append(f"  {path}: {units} PR(s), {waves} dependency level(s)")
            lines += [f"    ADVISORY: {a}" for a in self.advisories.get(path, [])]
        return "\n".join(lines)


def paths_for(source: Path, workdir: Path) -> orchestrate.RunPaths:
    """`dispatch_role()`'s `RunPaths`, rooted at `.reasona/log/prd/<source>/`
    beside `refine-plan`'s `plan/`, so reformatting a source and converging its
    output under the same stem never share state. The dispatch runs in
    `workdir` itself: nothing the repository tracks is written, so there is
    no run worktree to isolate it in."""
    rundir = workdir / ".reasona" / "log" / "prd" / source.stem
    return orchestrate.RunPaths(
        plan_file=source, operator_plan_file=source, repo_root=workdir, workdir=workdir,
        plan_name=source.stem, rundir=rundir, logdir=rundir / "logs",
        draft_orig=rundir / "draft.orig.md", cycles_path=rundir / "cycles.jsonl",
        state_path=rundir / "state.json", nb_closed_path=rundir / "non-blocking-closed.json",
        run_meta_path=rundir / "run_meta.json",
        is_git_repo=worktree.git_toplevel(workdir) == workdir, worktree=workdir,
    )


def _repo_state(workdir: Path) -> worktree_guard.WorktreeState:
    """`HEAD` and `git status`, minus this command's own `.reasona/` writes."""
    state = worktree_guard.capture(workdir)
    kept = [line for line in state.porcelain.splitlines() if not line[3:].startswith(_STATE_PREFIX)]
    return worktree_guard.WorktreeState(head=state.head, porcelain="\n".join(kept))


def _repo_change(before: worktree_guard.WorktreeState, after: worktree_guard.WorktreeState) -> str | None:
    if before == after:
        return None
    changed = sorted(set(after.porcelain.splitlines()) ^ set(before.porcelain.splitlines()))
    moved = [f"HEAD {before.head} -> {after.head}"] if before.head != after.head else []
    return (
        f"the dispatch changed the repository ({'; '.join(moved + changed)}) -- left as it is for you "
        "to inspect, and nothing was written to --out"
    )


def _check(staging: Path, files: list[str], baseline: int | None, workdir: Path) -> tuple[list[str], dict[str, tuple[int, int]]]:
    """Every violation the staged output has, and (units, levels) per file."""
    violations: list[str] = []
    if baseline is None:
        violations.append("the RESULT block carries no readable BASELINE count of the source's PRs")
    if not files:
        violations.append("the RESULT block names no FILES")
    for extra in sorted({p.name for p in staging.glob("*.md")} - set(files)):
        violations.append(f"{extra}: written to the staging directory but not listed in FILES")

    summaries: dict[str, tuple[int, int]] = {}
    for name in files:
        path = staging / name
        if Path(name).name != name or not name.endswith(".md"):
            violations.append(f"{name}: not a bare .md file name")
            continue
        if not path.is_file():
            violations.append(f"{name}: listed in FILES but not written")
            continue
        parsed = parse_plan.parse(str(path))
        if not parsed.get("has_manifest"):
            violations.append(f"{name}: no manifest ({parsed.get('reason')})")
            continue
        report = format_gate.gate(path, workdir)
        violations += [f"{name}: {v}" for v in report.get("violations", [])]
        summaries[name] = (len(parsed["pr_units"]), report.get("dag", {}).get("wave_count", 0))

    # Counted only once every listed file parsed: a missing file already
    # accounts for the difference, and would be named twice.
    units = sum(u for u, _ in summaries.values())
    if baseline is not None and len(summaries) == len(files) and units != baseline:
        violations.append(
            f"the source has {baseline} PR(s) by your own BASELINE, the output {units}: "
            "a PR was dropped, duplicated or invented"
        )
    return violations, summaries


def _deliver(staging: Path, out: Path, summaries: dict[str, tuple[int, int]], workdir: Path) -> MakePrdResult:
    taken = [str(out / name) for name in summaries if (out / name).exists()]
    if taken:
        return MakePrdResult(
            passed=False, reason=f"refusing to overwrite {', '.join(taken)} -- the reformatted file(s) are in {staging}",
        )
    out.mkdir(parents=True, exist_ok=True)
    written = []
    for name, (units, waves) in summaries.items():
        shutil.copyfile(staging / name, out / name)
        written.append((out / name, units, waves))
    found = {path: a for path, _, _ in written if (a := format_gate.advisories(path, workdir))}
    return MakePrdResult(passed=True, written=written, advisories=found)


def run(
    source: str | Path, *, workdir: str | Path, out_dir: str | Path | None = None,
    scope: str | None = None, dev_flag: str | None = None, profile_flag: str | None = None,
) -> MakePrdResult:
    source = Path(source).resolve()
    workdir = Path(workdir).resolve()
    if not source.is_file():
        return MakePrdResult(passed=False, reason=f"source not found: {source}")
    out = Path(out_dir).resolve() if out_dir else Path.cwd()

    project_cfg, global_cfg = config_file.load_project(workdir), config_file.load_global()
    profile = prompt_profile.resolve_profile_name(flag=profile_flag, project_cfg=project_cfg, global_cfg=global_cfg)
    try:
        prompt_profile.resolve(prompt_profile.REFORMAT_ROLE, workdir=workdir, profile=profile)
    except RuntimeError as exc:
        return MakePrdResult(passed=False, reason=str(exc))

    paths = paths_for(source, workdir)
    staging = paths.rundir / STAGING
    # A file an earlier run left here would read as this run's output.
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True)

    dev_model = model_config.resolve("dev", flag=dev_flag, project_cfg=project_cfg, global_cfg=global_cfg)
    spec = f"{dev_model.adapter}:{dev_model.model}:{dev_model.effort}"
    passes = 1 + config_file.resolve_limit(
        config_file.REFINE_PLAN, "format_fixes", project_cfg=project_cfg, global_cfg=global_cfg,
    )

    before = _repo_state(workdir)
    violations: list[str] = []
    for attempt in range(passes):
        group = run_artifacts.build_group(
            run_artifacts.DispatchDescriptor(rundir=paths.logdir, phase="main", cycle=f"c{attempt}", kind="dev", model=spec),
        )
        prompt = roles.reformat_prompt(
            source_file=str(source), repo_root=str(workdir), staging_dir=str(staging), out_dir=str(out),
            result_path=str(group.out), workdir=workdir, scope=scope, violations=violations, profile=profile,
        )
        try:
            text = orchestrate.dispatch_role(
                role="dev", label=STAGE_NAME, prompt=prompt, model=dev_model, group=group,
                paths=paths, cycle=attempt, phase="main", stage_name=STAGE_NAME,
            )
        except orchestrate.AbortRun as exc:
            return MakePrdResult(passed=False, reason=str(exc))

        if (change := _repo_change(before, _repo_state(workdir))) is not None:
            return MakePrdResult(passed=False, reason=change)
        result = roles.parse_reformat_result(text)
        if result.dev.role_status is roles.RoleStatus.INCONCLUSIVE:
            return MakePrdResult(passed=False, reason=f"dev INCONCLUSIVE at {spec}: no readable RESULT block -- {text[:300]}")
        if result.dev.result != "PASS":
            return MakePrdResult(passed=False, reason=f"dev reported FAIL: {result.dev.changes}")

        violations, summaries = _check(staging, result.files, result.baseline, workdir)
        if not violations:
            return _deliver(staging, out, summaries, workdir)

    return MakePrdResult(
        passed=False, reason=f"still failing after {passes} pass(es): {'; '.join(violations)} -- see {staging}",
    )
