"""B-5: a local CI gate -- dev-ralf runs `$CI_FAST` after every dev fix
(reverting the commit on failure) and a full `make ci` once before
`/gh-pr` (worker.md -> *Ship via /gh-pr* §4). reasona shipped with
neither: `acceptance.py`'s own module docstring names the gap directly --
"a plan that never writes an `acceptance:` block gets zero build/test
verification anywhere in reasona's pipeline, silently." The only
backstop was GitHub's own CI, checked by `gh_review.py` -- after the PR is
already public, and after paying a full CI round trip for a defect a local
`cargo check`/`go build` would have caught in seconds.

**Configured, not assumed** -- `acceptance.py`'s own reason for not doing
this (reasona cannot know a target repo's build command the way
dev-ralf's worker reads it from that repo's own `Makefile`) no longer holds
once the command is just another `.reasona/reasona.yaml` setting, the same
two-layer cascade every other role/model value already uses:

    ci:
      fast: "cargo check --workspace --all-targets"   # after every dev fix
      full: "make ci"                                  # once before /gh-pr
      doc: "make lint-md"                               # markdown-only units only

Unconfigured (no `ci:` key) -- both gates are a no-op, so upgrading with no
config change leaves every existing repo's behavior byte-for-byte
unchanged; this is opt-in, not a default that could break a target repo
whose fast/full commands are unknown or absent.

**`ci.doc`** -- a change whose files are all markdown has no source to
build or test; running `ci.fast`/`ci.full` against it would try to
compile/test a diff that touches no source at all. `classify_change()`
mirrors dev-ralf/gh-pr's own three-way split (SKILL.md §4): **source**
(any file outside `_NON_SOURCE_EXTENSIONS`) runs `ci.fast`/`ci.full` as
before; **doc** (markdown present, no source) runs `ci.doc` in its place
-- never as a fallback between the two, and never falling back to
`ci.fast`/`ci.full` when `ci.doc` itself is unconfigured (that would run a
source build against a markdown-only diff, exactly the case `ci.doc`
exists to avoid); **neither** (only non-source, non-markdown files --
`.json`/`.yaml`/`.toml`/`.lock`/..., or nothing at all changed) skips the
gate entirely, the same as an unconfigured command. Same `ci.doc` command
for both the iterative gate (`run_fast`, every dev-fix cycle) and the
pre-ship gate (`run_full`, once before `/gh-pr`) -- a markdown change has
no fast/full distinction the way a source build does.

**Classified from a live `git diff`, never cached.** dev-ralf/gh-pr computes
its own `$changed`/`$has_md`/`$non_md` fresh at every CI-gate dispatch,
explicitly never caching a classification across a PR's fix cycles -- a
fix cycle can add a source file to what started as a markdown-only diff,
and a stale classification from before that fix would keep routing to
`ci.doc`, which never runs the check that new source needs.
`classify_change()` mirrors this: it re-reads the unit worktree's actual
git state (committed-ahead-of-base, uncommitted, and untracked files)
every time it is called, not once per unit.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from reasona.config_file import RUN_PLAN_DEFAULTS

# worker.md's markdown-only CI substitution: "*.md only -> ci.doc, not
# ci.fast/ci.full". `.markdown` included alongside `.md` -- both are the
# same format, just a less common extension for it.
_MARKDOWN_EXTENSIONS = frozenset({".md", ".markdown"})

# dev-ralf/gh-pr SKILL.md §4 is an LLM-followed instruction, so its
# "source code ... when a non-markdown file's build impact is genuinely
# unclear, treat it as source" is a judgment call a human/model makes per
# diff. This module is plain code, not an LLM-interpreted skill, so that
# judgment becomes a fixed extension allowlist instead: anything with an
# extension NOT in this set counts as source. The non-markdown members
# mirror `pr_cycle._DOCS_ONLY_EXTENSIONS`'s own reasoning (config/manifest
# files that do not themselves get built or tested), plus `.lock` (a
# generated artifact, not source either).
_NON_SOURCE_EXTENSIONS = _MARKDOWN_EXTENSIONS | frozenset({".toml", ".yaml", ".yml", ".json", ".lock"})


def is_markdown_only(files: list[str] | None) -> bool:
    """True only when EVERY one of `files` is markdown. No files at all is
    NOT markdown-only -- that just means the caller has no file list to
    judge by, not that the change is known to be markdown, so the normal
    `ci.fast`/`ci.full` gate still runs (the safe default: running an
    unnecessary build costs time, skipping a needed one risks a broken
    commit surviving).

    A DECLARED-file-list check, not a diff -- kept for callers with only a
    plan unit's static `files:` metadata and no worktree to diff (e.g. a
    quick classification before a worktree exists). The actual CI-gate
    call sites use `classify_change()` instead, which reads the unit's
    live `git` state and can see files a fix cycle added after the plan
    was written -- see `classify_change()`'s own docstring."""
    if not files:
        return False
    return all(Path(f).suffix.lower() in _MARKDOWN_EXTENSIONS for f in files)


def _git_lines(args: list[str], workdir: Path) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), *args], capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if proc.returncode != 0:
        return []
    return [line for line in proc.stdout.splitlines() if line.strip()]


def _base_ref_resolvable(workdir: Path, base_branch: str) -> bool:
    """`workdir` is a real git repo AND `base_branch` names a real ref in
    it. Distinguishes "genuinely nothing changed" (a real repo, base
    resolves, diff is empty -- `classify_change()` should say `"neither"`)
    from "cannot even ask the question" (no repo, or `base_branch` unset
    or unreachable, e.g. a test double with no real git state, or a
    worktree not yet fully set up) -- the latter must NOT read as
    "neither" (which would silently skip `ci.fast`/`ci.full`); it falls
    back to `"source"` in `classify_change()`, the same safe default as an
    unset `base_branch`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(workdir), "rev-parse", "--verify", "--quiet", base_branch],
            capture_output=True, text=True, timeout=30,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def changed_files(workdir: Path, base_branch: str) -> set[str]:
    """The files this unit's branch will ship, right now -- dev-ralf/gh-pr's
    own `$changed` (SKILL.md §4): committed-ahead-of-`base_branch` ∪
    uncommitted (tracked) ∪ untracked. A `git` failure on any one of the
    three (not a git repo, `base_branch` not reachable) contributes an
    empty set for that piece rather than raising -- the same
    "malformed/unavailable input never crashes a gate" rule
    `config_file._ci_command()` already applies to a bad config value."""
    changed: set[str] = set()
    changed.update(_git_lines(["diff", "--name-only", f"{base_branch}...HEAD"], workdir))
    changed.update(_git_lines(["diff", "--name-only", "HEAD"], workdir))
    changed.update(_git_lines(["ls-files", "--others", "--exclude-standard"], workdir))
    return changed


def classify_change(workdir: Path, base_branch: str | None) -> str:
    """`"source"` | `"doc"` | `"neither"` -- see this module's own
    docstring for what each routes to. Recomputed fresh on every call from
    `workdir`'s live git state; callers must not cache the result across
    fix cycles (see module docstring, "Classified from a live git diff").

    `base_branch=None`, or a `base_branch` that does not resolve to a real
    ref in a real git repo at `workdir` (`_base_ref_resolvable()`), falls
    back to `"source"` -- the same safe default `is_markdown_only()` uses
    for an empty file list: an unnecessary `ci.fast`/`ci.full` run costs
    time, a skipped one risks a broken commit surviving. Only a resolvable
    `base_branch` with a genuinely empty diff reads as `"neither"`.
    """
    if not base_branch or not _base_ref_resolvable(workdir, base_branch):
        return "source"
    changed = changed_files(workdir, base_branch)
    if not changed:
        return "neither"
    if any(Path(f).suffix.lower() not in _NON_SOURCE_EXTENSIONS for f in changed):
        return "source"
    if any(Path(f).suffix.lower() in _MARKDOWN_EXTENSIONS for f in changed):
        return "doc"
    return "neither"


# Aligned with dev-ralf's own Bash-timeout guidance for these gates
# (worker.md -- Setup: "legitimately long commands (`make ci`, `cargo
# build`) -> explicit longer per-call Bash timeout"), agreed on and raised
# to 300s/1200s across both projects during a timeout-parity survey
# (`docs/ARCHITECTURE.md` §3.22).
DEFAULT_FAST_TIMEOUT = RUN_PLAN_DEFAULTS["ci_fast_timeout_s"]
DEFAULT_FULL_TIMEOUT = RUN_PLAN_DEFAULTS["ci_full_timeout_s"]


def _run(command: str, workdir: Path, timeout: int) -> tuple[bool, str]:
    try:
        proc = subprocess.run(
            command, shell=True, cwd=str(workdir),
            capture_output=True, text=True, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out after {timeout}s"
    except OSError as exc:
        return False, str(exc)
    tail = (proc.stdout + proc.stderr)[-2000:]
    return proc.returncode == 0, tail


def run_fast(workdir: Path, command: str | None, *, pre_fix_head: str | None, timeout: int = DEFAULT_FAST_TIMEOUT) -> tuple[bool, str]:
    """Run the fast CI check right after a dev fix commits. On failure,
    revert to `pre_fix_head` -- worker.md: "revert on failure". A fix that
    does not even compile must not survive into the next cycle's diff,
    where it would otherwise get re-reviewed (and likely re-reported) as
    if it were the reviewer's own finding rather than a broken fix attempt.

    A no-op `(True, "")` when `command` is `None` (the gate is not
    configured) -- callers do not need their own "is this configured"
    branch.
    """
    if not command:
        return True, ""
    ok, tail = _run(command, workdir, timeout)
    if not ok and pre_fix_head:
        subprocess.run(
            ["git", "-C", str(workdir), "reset", "--hard", pre_fix_head],
            capture_output=True, text=True, check=False,
        )
    return ok, tail


def run_full(workdir: Path, command: str | None, *, timeout: int = DEFAULT_FULL_TIMEOUT) -> tuple[bool, str]:
    """Run the full CI suite once, right before `/gh-pr` creates anything.
    No revert here -- this runs on a PR unit's accumulated commits, not one
    fix in isolation, so there is no single "pre" state reverting to would
    make correct; a failure here simply refuses to open the PR (matching
    worker.md's own §4: the gate blocks PR creation, it does not undo
    history). No-op `(True, "")` when unconfigured.
    """
    if not command:
        return True, ""
    return _run(command, workdir, timeout)
