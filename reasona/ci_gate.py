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
once the command is just another `.reasona/reasona.yml` setting, the same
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

import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field, replace
from enum import Enum
from pathlib import Path

from reasona import config_file, console
from reasona.agent import runner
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



def merged_into_own_source(workdir: Path, pre_merge: str, base_branch: str) -> bool:
    """Whether the merge that moved HEAD from `pre_merge` brought a change
    into a source file this unit's branch changes too. Two units editing
    one source file may run at once, and their merge can break the build
    with no conflict at all: one renames a name the other still calls.
    Source is what `classify_change()` calls source. A merge that moved
    nothing, or a `git` failure, reads as no."""
    incoming = set(_git_lines(["diff", "--name-only", pre_merge, "HEAD"], workdir))
    own = set(_git_lines(["diff", "--name-only", f"{base_branch}...HEAD"], workdir))
    return any(Path(f).suffix.lower() not in _NON_SOURCE_EXTENSIONS for f in incoming & own)

class CiScope(Enum):
    """Where a local gate sits relative to the PR, which is what `ci.checks`
    switches on (`config_file.CI_CHECKS`)."""

    BEFORE_PR = "before_pr"  # cycle-0, review and scan fixes, the pre-ship sync
    FROM_PR = "from_pr"      # the full check, a final-round sync, final-audit and ship fixes


def checks_skip(scope: CiScope, log_workdir: Path) -> str | None:
    """`"ci.checks=<value>"` when `ci.checks` turns this scope's local gates
    off, for the caller to report; `None` when they run."""
    checks = config_file.resolve_ci_checks(config_file.load_project(log_workdir), config_file.load_global())
    if checks == "all" or (checks == "pr" and scope is CiScope.FROM_PR):
        return None
    return f"ci.checks={checks}"


# Aligned with dev-ralf's own Bash-timeout guidance for these gates
# (worker.md -- Setup: "legitimately long commands (`make ci`, `cargo
# build`) -> explicit longer per-call Bash timeout"), agreed on and raised
# to 300s/1200s across both projects during a timeout-parity survey
# (`docs/ARCHITECTURE.md` §3.22).
DEFAULT_FAST_TIMEOUT = RUN_PLAN_DEFAULTS["ci_fast_timeout_s"]
DEFAULT_FULL_TIMEOUT = RUN_PLAN_DEFAULTS["ci_full_timeout_s"]


#: Where `discard()` pins a commit before reverting it away. Outside
#: `refs/heads/`, so it is not a branch and raises no `pull_request` event
#: -- this is a local safety net for the operator, not something to push.
DISCARDED_REF_PREFIX = "refs/discarded"


class CiOutcome(Enum):
    """What a CI run actually established.

    `FAIL` and `UNKNOWN` are BOTH "did not pass" and were once the same
    `False`, which is how a timeout came to revert a fix commit: the two
    call for opposite responses. Only `FAIL` is a verdict about the code.
    """

    PASS = "pass"
    FAIL = "fail"        # the command ran to completion and rejected the code
    UNKNOWN = "unknown"  # timed out, or could not be launched -- nothing checked


class OnUnfinished(Enum):
    """What a fix's gate does with a run that did not finish
    (`CiOutcome.UNKNOWN`). The fix commit is kept under either: only what
    happens before the caller reads the outcome differs."""

    #: Go on. Review and scan fixes: the full check before the PR opens
    #: still stands between the commit and a PR.
    KEEP = "keep"
    #: Run the gate once more. Final-stage fixes: the PR is open, the full
    #: check is behind them, and nothing local runs before the merge.
    RERUN = "rerun"


@dataclass(frozen=True)
class CiRun:
    """One CI gate invocation: what it established, what it printed, and
    the commit `discard()` destroyed afterwards (`None` until it does)."""

    outcome: CiOutcome
    tail: str
    discarded: str | None = None
    #: Path to this run's output IN FULL, written only when it discarded a
    #: commit and the caller named a `preserve_dir`. `tail` keeps the last
    #: `TAIL_BYTES` and `summary()` cuts that again, so a suite whose
    #: failing assertion scrolled out of that window left nothing to
    #: diagnose from afterwards -- measured on a target-repo scan
    #: cycle reverted by `audit_target_selection`, where which of its 13
    #: tests failed was gone and 180 later reruns under load reproduced
    #: nothing. The commit was already pinned under `DISCARDED_REF_PREFIX`;
    #: this is the other half of the same forensic pair.
    discard_log: str | None = None
    #: Whether a `format_command` actually changed this fix's commit before
    #: the gate ran. Reported, never gating -- it exists so an operator can
    #: see that a round was saved rather than spent.
    formatted: bool = False
    #: Whether `discarded` holds uncommitted work the gate snapshotted before
    #: its reset, rather than only a commit the fix made. Read by the dev-fix
    #: report, which must not call an uncommitted edit "the fix commit".
    discarded_uncommitted: bool = False
    #: The run's output IN FULL. `tail` is what a prompt can carry; this is
    #: what `discard()` writes to `discard_log`. Out of `repr`, which would
    #: otherwise print every byte of a failing suite.
    output: str = field(default="", repr=False)

    @property
    def passed(self) -> bool:
        return self.outcome is CiOutcome.PASS

    @property
    def headline(self) -> str:
        """What failed, on one line, read from the whole output:
        `target=clippy -- error: very complex type used --> src/x.rs:41:17`.
        Empty for a pass, or when nothing printed reads as an error."""
        target, section = self._failure()
        parts = [f"target={target}"] if target else []
        if section:
            where = section[1].strip() if len(section) > 1 and section[1].lstrip().startswith("-->") else ""
            parts.append(f"{section[0].strip()} {where}".rstrip())
        return " -- ".join(parts)

    @property
    def target(self) -> str | None:
        """The make target that failed: `None` for a pass, or for a command
        that is not make."""
        return self._failure()[0]

    @property
    def first_error(self) -> str:
        """The failed make target and the first error's block, for a fix
        prompt whose tail another gate's output filled."""
        target, section = self._failure()
        return "\n".join(([f"target={target}"] if target else []) + section)

    @property
    def host_fault(self) -> str:
        """The line saying the machine, not the change, failed this run --
        `""` for a pass, or for a failure that printed none
        (`_HOST_FAULT`)."""
        if self.outcome is not CiOutcome.FAIL:
            return ""
        match = _HOST_FAULT.search(self.output or self.tail)
        return match.group(0).strip() if match else ""

    def _failure(self) -> tuple[str | None, list[str]]:
        if self.outcome is not CiOutcome.FAIL:
            return None, []
        lines = (self.output or self.tail).splitlines()
        return _failed_target(lines), _error_block(lines)

    def summary(self, full_log: str | None = None) -> str:
        """Verb, recovery path, evidence -- for an operator reading a
        blocked run. Says nothing about reverting: only `discard()` ever
        reverts, so that wording belongs to its caller rather than here,
        where `run_full()` would claim a rollback it never performed.
        `full_log` names where the whole output was kept, ahead of the
        tail."""
        if self.outcome is CiOutcome.PASS:
            return "passed"
        verb = "did not finish" if self.outcome is CiOutcome.UNKNOWN else "failed"
        what = "uncommitted work" if self.discarded_uncommitted else "commit"
        kept = (
            f" (the discarded {what} is kept at {DISCARDED_REF_PREFIX}/{self.discarded})"
            if self.discarded else ""
        )
        where = f" (full output: {full_log})" if full_log else ""
        headline = f" [{self.headline}]" if self.headline else ""
        return f"{verb}{headline}{kept}{where}: {self.tail[-500:]}"


# A make recipe that failed. `make -j` runs gates side by side, so the
# failing one's line comes first and the outer `make: *** [ci]` last.
# make 3.81 prints `[clippy]`, make 4 `[Makefile:159: clippy]`.
#: A line the build printed because the host failed it: the toolchain's own
#: directory gone, the disk full, the kernel killing a process. No edit
#: answers one. Each alternative is a shape measured on target-repo
#: (plan 64 pr-4/14/35/54, plan 66-4 pr-58) -- Xcode's developer directory
#: briefly missing, a full disk and memory pressure while units built side
#: by side -- and each cleared within a minute. The whole phrase is
#: matched, not a bare `SIGKILL` or `space`, so a test named for either
#: still reads as the code's failure.
_HOST_FAULT = re.compile(
    r"^.*(?:developer directory '[^']*' isn't accessible"
    r"|\bNo space left on device\b"
    r"|\(signal: 9, SIGKILL\b).*$",
    re.MULTILINE,
)

_MAKE_FAILED = re.compile(r"^make(?:\[\d+\])?: \*\*\* \[(?:.*?:\d+: )?([^\]]+)\] Error")
# The first line of an error: rustc/clippy `error:` / `error[E0308]:`,
# pytest's `FAILED`, a Rust panic; `go test`'s `--- FAIL:` and the package
# `FAIL` line under it, unittest's `FAIL:`, a Go `panic:`, and a Go
# diagnostic located to the column (`go build`, `go vet`, golangci-lint).
# A `.go:<line>:` with no column is a test's or a program's own log line.
_ERROR_LINE = re.compile(
    r"^\s*(?:error(?:\[\w+\])?:|FAILED\b|--- FAIL:|FAIL(?::|\s|$))"
    r"|^panic: "
    r"|^\S+\.go:\d+:\d+: "
    r"|\bpanicked at\b"
)
# An error block ends at its first blank line; this caps one that never does.
_ERROR_BLOCK_LINES = 40


def _failed_target(lines: list[str]) -> str | None:
    return next((m.group(1) for line in lines if (m := _MAKE_FAILED.match(line))), None)


def _error_block(lines: list[str]) -> list[str]:
    start = next((i for i, line in enumerate(lines) if _ERROR_LINE.search(line)), None)
    if start is None:
        return []

    block: list[str] = []
    for line in lines[start:start + _ERROR_BLOCK_LINES]:
        if not line.strip():
            break
        block.append(line)
    return block


#: How much of a CI run's output `CiRun.tail` keeps. Enough to name a
#: failing assertion, small enough to sit inside a prompt beside findings.
#: What it drops is why a DISCARDED run's full output is written to a file
#: as well -- see `discard()`'s `preserve_dir`.
TAIL_BYTES = 2000


def _run(command: str, workdir: Path, timeout: int) -> tuple[CiOutcome, str]:
    """Returns the run's outcome and its output IN FULL -- callers truncate
    for `CiRun.tail`. Full because a discarded run's output is preserved on
    disk, and truncating here would leave nothing to preserve.

    One pipe for both streams, so the output reads in the order it was
    printed. cargo prints each test binary's `Running` line to stderr and
    its failing assertion to stdout; joined stdout-first, every `Running`
    line landed after the assertion and filled the tail
    (target-repo plan 56)."""
    try:
        proc = runner.capture(command, cwd=str(workdir), timeout=timeout)
    except OSError as exc:
        return CiOutcome.UNKNOWN, str(exc)
    # What it printed before the kill names what it was stuck on, e.g.
    # cargo's "Blocking waiting for file lock".
    if proc.timed_out:
        printed = proc.output.rstrip("\n")
        verdict = f"timed out after {timeout}s"
        return CiOutcome.UNKNOWN, f"{printed}\n{verdict}" if printed else verdict
    full = proc.output
    outcome = CiOutcome.PASS if proc.rc == 0 else CiOutcome.FAIL
    # A shell reports "could not start the program" as 126/127 rather than
    # by failing to spawn -- the OSError above never sees it, because the
    # SHELL started fine. Same non-verdict as a timeout: the check did not
    # run, so it said nothing about the code.
    if proc.rc in (126, 127):
        outcome = CiOutcome.UNKNOWN
    return outcome, full


#: The identity a commit this gate writes itself is made under -- a
#: formatter's amend and a discarded-work snapshot. A unit worktree need not
#: carry a `user.email` of its own.
_REASONA_IDENTITY = ("-c", "user.email=reasona@local", "-c", "user.name=reasona")

#: A pathspec that leaves out reasona's own runtime state -- the synced
#: config copy, a unit's acceptance file. Never part of a fix, whether or
#: not the target repository ignores `.reasona/`.
_OWN_STATE_EXCLUDE = ":(exclude).reasona"


def _git(workdir: Path, *args: str, env: dict[str, str] | None = None) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(workdir), *args], capture_output=True, text=True, check=False, env=env,
    )
    return proc.stdout.strip() if proc.returncode == 0 else None


def _git_failure(workdir: Path, *args: str) -> str | None:
    """Run git: `None` on success, else what it said, on one line."""
    proc = subprocess.run(["git", "-C", str(workdir), *args], capture_output=True, text=True, check=False)
    if proc.returncode == 0:
        return None
    said = " | ".join(line.strip() for line in (proc.stderr or proc.stdout).splitlines() if line.strip())
    return said[:300] or f"exit {proc.returncode}"


def _unstage(workdir: Path, step: str, failure: str) -> None:
    """Undo the `git add` a commit that failed made, and say why it failed.

    Left staged, the files block the next base merge ("Your local changes
    ... would be overwritten by merge") with nothing saying where they came
    from. Unstaged, the worktree still holds them."""
    _git(workdir, "reset", "-q")
    console.report("reasona", f"git {step} failed -- {failure}; its files are left unstaged")


def _snapshot_worktree(workdir: Path) -> str | None:
    """Everything uncommitted in `workdir` -- tracked edits and new
    untracked files, ignored files excluded -- as one commit object whose
    parent is HEAD, or `None` when there is nothing uncommitted to keep (or
    git cannot say, in which case the caller proceeds as it always did).

    Built through a scratch index (`GIT_INDEX_FILE`), so neither the real
    index nor the stash stack is touched: `git stash` is shared with every
    other worktree of this repository, and another session may be pushing
    or popping it. The commit sits on no branch -- the caller pins it under
    `DISCARDED_REF_PREFIX`, the same place a discarded commit goes.
    """
    if not _git(workdir, "status", "--porcelain"):
        return None
    head = _git(workdir, "rev-parse", "HEAD")
    if not head:
        return None
    scratch = tempfile.mkdtemp(prefix="reasona-ci-snapshot-")
    try:
        env = {**os.environ, "GIT_INDEX_FILE": os.path.join(scratch, "index")}
        if _git(workdir, "read-tree", head, env=env) is None:
            return None
        if _git(workdir, "add", "-A", env=env) is None:
            return None
        tree = _git(workdir, "write-tree", env=env)
        if not tree:
            return None
        return _git(
            workdir, *_REASONA_IDENTITY, "commit-tree", tree, "-p", head,
            "-m", "reasona: uncommitted work the CI gate discarded, kept before its reset",
            env=env,
        ) or None
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def is_repeat_failure(previous_tail: str | None, current_tail: str) -> bool:
    """Whether a CI loop just produced the SAME failure it produced last
    round -- the signal that one more dev dispatch is one more of the round
    that just failed.

    **Why the loops need it.** Every budgeted CI loop here dispatches `dev`
    with the failing output and re-runs the gate. That converges when each
    round closes something and surfaces the next, and it burns the whole
    allowance for nothing when the failure cannot be fixed by an edit at
    all -- a flaky test, an environment fault, or a defect the role keeps
    not seeing. Identity separates the two, and it is the operator's own
    rule: a failure that repeats unchanged fails; one that keeps changing
    keeps earning rounds.

    **Byte identity, deliberately, and that makes it conservative.** A tail
    carrying a duration, a temp path or a run id never compares equal even
    when the underlying failure is the same, so this UNDER-reports: it can
    fail to notice a repeat, and can never invent one. The failure mode of
    a false positive is ending a unit that one more round would have closed
    -- exactly what issue #21 measured -- so the asymmetry is the right way
    round. Anything looser (normalizing numbers, fuzzy matching) buys a
    little detection for the risk of that.

    **Order matters against issue #33.** Until a discarded fix's CI output
    reached the next dispatch, a repeating tail meant only that `dev` was
    never told what happened -- target-repo plan 55 PR 7 repeated
    one clippy failure five times for that reason, and it was fixable. That
    gap is closed first; only after it does an unchanged tail mean the role
    saw the failure and could not fix it.

    An empty tail is never a repeat: two runs that printed nothing say
    nothing about each other, and ending a unit on absent evidence is not
    the same as ending it on evidence.
    """
    if not previous_tail or not current_tail:
        return False
    return previous_tail == current_tail


def fold_uncommitted(workdir: Path, pre_fix_head: str | None) -> bool:
    """Fold everything the dispatch left uncommitted into the commit it made.
    Returns whether anything was folded.

    A gate reads the working tree; a push carries only commits. Work a fix
    edited but never committed is judged by the gate and missing from the
    remote -- target-repo plan 56 PR 2, where a fix committed part
    of its work and the rest reached no commit at all. Folded, the tree the
    gate judges is the tree that ships.

    Everything git does not ignore goes in, not only the manifest's files:
    a new file the plan never named is more often part of the fix than
    scratch, and scratch that gets folded still meets compliance and a FULL
    re-review before any merge, while a needed file left out surfaces only
    on the remote. reasona's own `.reasona/` never goes in
    (`_OWN_STATE_EXCLUDE`).

    **Only onto a commit this dispatch made** -- the formatter's own rule,
    since `--amend` rewrites whatever HEAD is. A dispatch that committed
    nothing is the named retry's case (`cycle_gate.evaluate()`'s
    `last_fix_uncommitted`), where the role decides what belongs to its fix.

    Best-effort: a git failure returns False and leaves the tree alone.
    """
    if not pre_fix_head:
        return False
    head = _git(workdir, "rev-parse", "HEAD")
    if not head or head == pre_fix_head:
        return False
    if not _git(workdir, "status", "--porcelain", "--", ".", _OWN_STATE_EXCLUDE):
        return False
    if _git(workdir, "add", "-A", "--", ".", _OWN_STATE_EXCLUDE) is None:
        return False
    failure = _git_failure(workdir, *_REASONA_IDENTITY, "commit", "--amend", "--no-edit")
    if failure is not None:
        _unstage(workdir, "commit --amend", failure)
        return False
    return True


#: The subject of the commit `commit_left_behind()` makes.
LEFT_BEHIND_SUBJECT = "chore: changes left uncommitted in the worktree"


def commit_left_behind(workdir: Path) -> tuple[str, ...]:
    """Commit what the steps before left uncommitted, staged or not, as one
    new commit, so a base merge can run over it. Returns the files
    committed; `()` for none, and when the commit fails.

    project-c, twice: a formatter's fold staged its files and then
    could not amend, and a run stopped between the two. Each time the next
    merge of base refused to run over the files and the unit blocked until
    an operator committed them. They are the unit's own work; final_audit
    and the full check read them after the merge.

    A new commit, not an amend: HEAD may already be pushed. Never during a
    merge in progress, which dev concludes: a commit here would conclude it
    with its conflict markers in. reasona's own `.reasona/` stays out."""
    if _git(workdir, "rev-parse", "-q", "--verify", "MERGE_HEAD") is not None:
        return ()
    if not _git(workdir, "status", "--porcelain", "--", ".", _OWN_STATE_EXCLUDE):
        return ()
    if _git(workdir, "add", "-A", "--", ".", _OWN_STATE_EXCLUDE) is None:
        return ()

    files = tuple(_git_lines(["diff", "--cached", "--name-only"], workdir))
    failure = _git_failure(workdir, *_REASONA_IDENTITY, "commit", "-q", "-m", LEFT_BEHIND_SUBJECT)
    if failure is not None:
        _unstage(workdir, "commit", failure)
        return ()
    return files


#: Where `restore_history()` keeps the head a fix rewrote history into.
REWRITTEN_REF_PREFIX = "refs/rewritten"


def restore_history(workdir: Path, pre_fix_head: str | None) -> str | None:
    """Put a fix that rewrote history back on top of where it started.
    Returns the rewritten head, kept under `REWRITTEN_REF_PREFIX`, or
    `None` when the fix built on `pre_fix_head` (or it cannot be told).

    A fix that amends, rebases or resets below `pre_fix_head` leaves a
    head the PR branch cannot fast-forward to. project-d pr-20 amended
    a pushed commit on a reviewer's word about its message, and the
    pre-merge push was refused -- the unit blocked, and an operator
    force-pushed it by hand. The dev preamble forbids the rewrite; this is
    what holds when a model does it anyway.

    The fix's tree is kept, as one new commit on `pre_fix_head` carrying
    the rewritten head's message: what dev changed survives, the history
    under it does not change. A rewrite that changed only a message leaves
    nothing to commit, so HEAD is `pre_fix_head` again and the fix reads
    as having made no commit. Runs before `fold_uncommitted()`, which
    would otherwise amend the rewritten commit.
    """
    if not pre_fix_head or _git(workdir, "rev-parse", "--verify", "-q", f"{pre_fix_head}^{{commit}}") is None:
        return None
    head = _git(workdir, "rev-parse", "HEAD")
    if not head or _git(workdir, "merge-base", "--is-ancestor", pre_fix_head, head) is not None:
        return None
    _git(workdir, "update-ref", f"{REWRITTEN_REF_PREFIX}/{head}", head)
    if _git(workdir, "reset", "-q", "--soft", pre_fix_head) is None:
        return None
    # `--quiet` exits 1 on a difference, which `_git()` reads as None.
    if _git(workdir, "diff", "--cached", "--quiet") is None:
        _git(workdir, *_REASONA_IDENTITY, "commit", "-q", "-C", head)
    return head


def _apply_formatter(command: str, workdir: Path, pre_fix_head: str, timeout: int) -> bool:
    """Run `command`, and fold whatever it changed into the fix commit that
    HEAD already holds. Returns whether anything changed.

    **Why before the gate, not as a fix round.** A project's CI is normally
    a fail-fast chain -- `fmt-check -> clippy -> check-test-groups -> test`
    in the repository this was measured against -- so a formatting break
    hides every layer behind it, and N independent problems cost N fix
    rounds no matter how capable the role is. Across target-repo
    plan 55, `fmt-check` caused 6 of 17 reverts: the single largest cause of
    discarded work, and the only one a COMMAND rather than judgment can
    clear. Telling the role to run the formatter itself did not work --
    that repository's own agent guide already says to, in the role's
    context, and dispatches still ended unformatted (issue #36).

    **Amended, never a second commit.** A stray "apply formatting" beside
    the fix is noise in the squash message this pipeline builds, and it
    would make the fix two commits for the recheck route to reason about.

    **Only when this fix actually committed something.** `--amend` rewrites
    whatever HEAD happens to be; with no commit of this fix's there is
    nothing of this fix's to amend, and reformatting somebody else's commit
    is not this gate's business.

    **Best-effort throughout.** Formatting is a convenience this gate
    offers. A formatter that is missing, broken or slow must leave the run
    exactly as it would have been without one -- never a failure of its
    own, which is why every failure path here returns False rather than
    raising.
    """
    head = _git(workdir, "rev-parse", "HEAD")
    if not head or head == pre_fix_head:
        return False
    try:
        proc = runner.capture(command, cwd=str(workdir), timeout=timeout)
    except OSError:
        return False
    if proc.rc != 0:
        return False

    return fold_uncommitted(workdir, pre_fix_head)


def run_fast(
    workdir: Path, command: str | None, *, pre_fix_head: str | None,
    timeout: int = DEFAULT_FAST_TIMEOUT, format_command: str | None = None,
) -> CiRun:
    """Run the fast CI check right after a dev dispatch commits.

    `pre_fix_head` is the sha that dispatch started from -- how the
    formatter below knows there is a commit of this dispatch's own to fold
    formatting into.

    **A verdict, never a revert.** A failure returns and leaves the tree as
    it was. Throwing the work away is the caller's decision, made with
    `discard()` -- and a caller with an allowance first spends it repairing
    the fix in place (`ci_fix.run_rounds()`), since a fix that fails one
    assertion is nearly all of a correct one. Deciding here, before any
    caller could try, is what threw away target-repo plan 56
    PR-10's fix c4 over a single assertion, after which the next discard
    ended the unit.

    A no-op PASS when `command` is `None` (the gate is not configured) --
    callers do not need their own "is this configured" branch.
    """
    # What the fix left uncommitted joins its commit first, so the formatter
    # and the gate below both work on the tree that ships.
    fold_uncommitted(workdir, pre_fix_head)
    # Before the gate and before the early return: an unconfigured `ci.fast`
    # still leaves a fix commit worth formatting, and the next gate that
    # DOES run (`run_full()` before the PR) reads the same tree.
    formatted = (
        _apply_formatter(format_command, workdir, pre_fix_head, timeout)
        if (format_command and pre_fix_head) else False
    )
    if not command:
        return CiRun(CiOutcome.PASS, "", formatted=formatted)

    outcome, full = _run(command, workdir, timeout)
    return CiRun(outcome, full[-TAIL_BYTES:], formatted=formatted, output=full)


def keep_log(directory: Path | None, name: str, text: str) -> str | None:
    """`text` whole, as `name` under `directory`, for an operator reading a
    failure a prompt's tail cut. `None` without a `directory`, or when the
    write fails: a kept log is forensics, and failing to write one must
    never fail the gate that produced it."""
    if directory is None:
        return None
    try:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / name
        path.write_text(text, encoding="utf-8", errors="replace")
        return str(path)
    except OSError:
        return None


def discard(
    workdir: Path, run: CiRun, *, pre_fix_head: str | None, preserve_dir: Path | None = None,
) -> CiRun:
    """Throw away the work `run` failed, back to `pre_fix_head`.

    worker.md's "revert on failure": a fix that does not even compile must
    not survive into the next cycle's diff, where it would be re-reviewed
    (and likely re-reported) as if it were the reviewer's own finding
    rather than a broken fix attempt.

    **Only a FAIL.** A timeout or a command that never launched
    (`CiOutcome.UNKNOWN`) establishes nothing about the code, and reverting
    on it destroys a fix on no evidence -- 54-2 pr-1, where `make ci-fast`
    ran past a 300s budget on a Rust workspace and a commit dev had
    verified (clippy clean, 89 tests green) was thrown away. The unverified
    commit is kept instead, and a too-small budget costs a slow cycle
    rather than the work. What stands between that commit and the merge
    depends on the stage: for a review or scan fix the pre-PR `run_full()`
    gate, and for a final-stage fix, which that gate is behind, its caller
    (`OnUnfinished.RERUN`, then a block on `RoleRunResult.ci_unfinished`). A run
    that passed, and a caller with no `pre_fix_head` to go back to, get
    `run` back untouched.

    **Discarded work is pinned before it is dropped -- a commit, uncommitted
    edits, or both.** `reset --hard` is the only step in this pipeline that
    destroys work outright, and what it drops is reachable from nothing
    afterwards -- `git gc` eventually collects the one commit an operator
    would most want to read. Pinning it under `DISCARDED_REF_PREFIX` costs
    one ref and keeps it readable. `preserve_dir`, when given, gets the
    run's output in full beside it (`CiRun.discard_log`).
    """
    if run.outcome is not CiOutcome.FAIL or pre_fix_head is None:
        return run

    discarded, discarded_uncommitted = pin_and_reset(workdir, pre_fix_head)

    # The output that condemned it, kept whole and named for what was kept, so
    # an operator holding the rescue ref can read why it was dropped. Only
    # on an actual discard: a file explaining a revert that never happened
    # is noise.
    discard_log = (
        keep_log(preserve_dir, f"ci-discard-{discarded[:12]}.log", run.output or run.tail)
        if discarded else None
    )

    return replace(
        run, discarded=discarded, discard_log=discard_log,
        discarded_uncommitted=discarded_uncommitted,
    )


def pin_and_reset(workdir: Path, pre_fix_head: str) -> tuple[str | None, bool]:
    """Reset to `pre_fix_head`, pinning what the reset destroys first.

    Returns the pinned sha under `DISCARDED_REF_PREFIX` (`None` when there
    was nothing to keep) and whether uncommitted work was part of it.
    """
    # Everything the reset below is about to destroy is kept first, in one
    # ref: the fix's own commit, uncommitted work on top of it, or both.
    # Uncommitted work used to be left to the reset ("a failure over an
    # uncommitted tree drops edits `reset --hard` was always going to drop")
    # -- but the reset destroys an uncommitted edit exactly as outright as a
    # commit, with no ref and no log, and a fix that edits without committing
    # is a real, measured shape (target-repo plan 56 PR 2). A
    # snapshot's parent is HEAD, so pinning it keeps a commit beneath it
    # reachable too.
    head = _git(workdir, "rev-parse", "HEAD")
    snapshot = _snapshot_worktree(workdir)
    pinned = snapshot or (head if head and head != pre_fix_head else None)
    if pinned:
        _git(workdir, "update-ref", f"{DISCARDED_REF_PREFIX}/{pinned}", pinned)

    _git(workdir, "reset", "--hard", pre_fix_head)
    return pinned, snapshot is not None


def run_full(workdir: Path, command: str | None, *, timeout: int = DEFAULT_FULL_TIMEOUT) -> CiRun:
    """Run the full CI suite once, right before `/gh-pr` creates anything.
    No revert here -- this runs on a PR unit's accumulated commits, not one
    fix in isolation, so there is no single "pre" state reverting to would
    make correct; a failure here simply refuses to open the PR (matching
    worker.md's own §4: the gate blocks PR creation, it does not undo
    history). No-op `(True, "")` when unconfigured.
    """
    if not command:
        return CiRun(CiOutcome.PASS, "")
    outcome, full = _run(command, workdir, timeout)
    return CiRun(outcome, full[-TAIL_BYTES:], output=full)
