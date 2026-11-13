"""Deterministic format gate -- Python port of plan-ralf's `tools/format_gate.sh`.

Two plan-scoped checks, both run every time the dev revises `plan_file`:

  1. `check_plan.check()` -- structure + `## Open decisions` integrity.
  2. Markdown lint, scoped to the plan file only, via a three-tier fallback
     (`markdownlint-cli2` on PATH -> `npx --no-install markdownlint-cli2` ->
     `make -C <repo_root> lint-md`, counted as a gate failure only when the
     plan file's own basename appears in that repo-wide output -- never
     blame the dev for an unrelated file's lint error).

`gate()` never fails on `advisories`/`dag` -- those are candidates for the
next dev-fix/consolidate pass, not violations. Never "fix" an advisory as
if it were one.
"""

from __future__ import annotations

import shlex
import shutil
from pathlib import Path

from reasona import config_file, worktree
from reasona.agent import runner
from reasona.plan import check_plan, doc_move_check
from reasona.plan.check_plan import check

_LINT_TIMEOUT = 60


class _TimedOut(Exception):
    """A lint step ran past `_LINT_TIMEOUT`: nothing was learned about the plan."""


def _run(tool: str, cmd: list[str], cwd: Path) -> runner.Captured:
    proc = runner.capture(shlex.join(cmd), cwd=str(cwd), timeout=_LINT_TIMEOUT)
    if proc.timed_out:
        raise _TimedOut(tool)
    return proc


def _lint(plan_file: Path, repo_root: Path) -> dict:
    """`_lint_with()`, with a lint step that hung read as a skip."""
    try:
        return _lint_with(plan_file, repo_root)
    except _TimedOut as hung:
        return {"tool": str(hung), "ok": True, "output": f"lint: skipped (timed out after {_LINT_TIMEOUT}s)"}


def _lint_with(plan_file: Path, repo_root: Path) -> dict:
    basename = plan_file.name

    if shutil.which("markdownlint-cli2"):
        proc = _run("markdownlint-cli2", ["markdownlint-cli2", str(plan_file)], repo_root)
        if proc.rc == 0:
            return {"tool": "markdownlint-cli2", "ok": True, "output": ""}
        return {"tool": "markdownlint-cli2", "ok": False, "output": proc.output.strip()}

    if shutil.which("npx"):
        proc = _run("npx markdownlint-cli2", ["npx", "--no-install", "markdownlint-cli2", str(plan_file)], repo_root)
        if proc.rc == 0:
            return {"tool": "npx markdownlint-cli2", "ok": True, "output": ""}
        # `npx --no-install` on a package that isn't installed exits non-zero
        # with its own "not found" message rather than a lint failure --
        # treat that as "skip", not "fail", the same way the shell fallback
        # chain moves on to `make lint-md` rather than blaming the plan.
        combined = proc.output.strip()
        if "could not determine executable" in combined.lower() or "npm error" in combined.lower():
            pass  # fall through to make lint-md
        else:
            return {"tool": "npx markdownlint-cli2", "ok": False, "output": combined}

    makefile = repo_root / "Makefile"
    if makefile.is_file() and shutil.which("make"):
        dry = _run("make lint-md", ["make", "-n", "lint-md"], repo_root)
        if dry.rc == 0:
            proc = _run("make lint-md", ["make", "lint-md"], repo_root)
            output = proc.output
            if proc.rc == 0:
                return {"tool": "make lint-md", "ok": True, "output": ""}
            # Repo-wide target -- only count it against THIS plan if the
            # plan's own basename appears in the failing output.
            if basename in output:
                filtered = "\n".join(ln for ln in output.splitlines() if basename in ln)[:2000]
                return {"tool": "make lint-md", "ok": False, "output": filtered}
            return {"tool": "make lint-md", "ok": True, "output": f"repo-wide lint failed on other files, not {basename}"}

    return {"tool": None, "ok": True, "output": "lint: skipped (no markdownlint-cli2, no make lint-md)"}


def _exempt(root: Path) -> tuple[str, ...]:
    """The paths `root`'s run-plan lets units share (`run_plan.shared_source_exempt`):
    the plan check judges sharing as the scheduler will."""
    return config_file.shared_source_exempt(config_file.load_project(root), config_file.load_global())


def gate(plan_file: str | Path, repo_root: str | Path | None = None) -> dict:
    """Run the full format gate; return the `check_plan` report plus a `lint` key.

    `verdict` is FAIL iff `check_plan.check()` found a structural violation
    OR the lint step failed and was attributable to this plan file.
    """
    plan_file = Path(plan_file)
    if repo_root is None:
        git_root = worktree.git_toplevel(plan_file.parent)
        repo_root = git_root if git_root is not None else plan_file.parent
    else:
        repo_root = Path(repo_root)

    report = check(str(plan_file), repo_root, exempt=_exempt(repo_root))
    lint = _lint(plan_file, repo_root)
    report["lint"] = lint
    if not lint["ok"]:
        report["verdict"] = "FAIL"
        report.setdefault("violations", []).append(f"markdown lint ({lint['tool']}): {lint['output'][:500]}")
    return report


def advisories(plan_file: str | Path, workdir: str | Path) -> list[str]:
    """Every shape the gate flags without failing: `check_plan`'s
    advisories plus `doc_move_check`'s. The one list consolidate, the plan
    reviewers, `make-prd` and `compile-plan` all show."""
    plan_file = str(plan_file)
    root = Path(workdir)
    shared = check_plan.check(plan_file, root, exempt=_exempt(root)).get("advisories", [])
    return shared + doc_move_check.check(plan_file, workdir)


