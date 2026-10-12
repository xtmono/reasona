"""The one subprocess-run helper every git/gh-calling module in this
package shares -- `final_phase.py`, `worktree.py`, `gh_pr.py`,
`gh_review.py`, `gh_review_watch.py`. Extracted rather than left as
`final_phase.py`'s own private `_run()` once a second module needed the
exact same timeout/error-shape handling; duplicating it per module would
have meant four places to keep in sync on the next fix.

**Transience is decided here, once.** Every `gh` and network `git` call
this package makes can fail for two unrelated reasons: the repository
said no (a rejected push, a PR that does not exist, a missing binary), or
the network did (a 502 from `api.github.com`, a reset connection, a
secondary rate limit). The first reproduces exactly on a second attempt;
the second usually does not. Nothing distinguished them before, so every
caller treated a GitHub incident as a verdict about the code -- which is
how a crashed CI job reached a dev agent as "CI is failing, apply the
smallest targeted fix" and burned a whole fix budget on nothing
Putting the judgment in each of the ~30 call sites is how
they drift apart, so it lives here and they read it.

**Retrying is opt-in.** `run()` never retries on its own, because half
the callers are mutating: a `gh pr create` that timed out may well have
created the PR, and a retried `gh api -X POST .../comments` double-posts.
A call site passes `retries=` only when repeating the command is safe --
reads, and the pushes/fetches whose second attempt is a no-op when the
first actually landed.
"""

from __future__ import annotations

import re
import subprocess
import time
from pathlib import Path

#: Exit codes that are transient regardless of what was printed. 124 is
#: `run()`'s own timeout code below; a command that ran out of wall clock
#: reaching GitHub is the same event as one that got a 502 from it.
TRANSIENT_EXIT_CODES = frozenset({124})

#: Matched against the FAILURE channel only (see `is_transient`). Most
#: alternatives name a way the network, not the repository, refused; the
#: `cannot lock ref` one instead names a LOCAL race, not a network one --
#: worktrees share one `.git`, so two sibling units' own `git fetch
#: origin` (each a separate process, `final_phase._run_sync_cycle()`)
#: can race to update `refs/remotes/origin/main` at the same instant, and
#: the loser gets git's own ref-lock error, not a rejected fetch. That
#: race clears itself as soon as the winner's fetch finishes -- a second
#: attempt after `_BACKOFF_SECONDS` below almost always succeeds -- so it
#: belongs in this set even though nothing about it is a network failure.
#: Real incident: project-e `54-1-recovered-review-fixes-plan`, 2026-09-06 --
#: `pr-1` and `pr-2` both entered `pre-ship sync` in the same instant and
#: `pr-1`'s fetch lost the race, blocking the whole unit on a race that
#: had already resolved itself by the time anyone read the report.
_TRANSIENT_RE = re.compile(
    r"""(
        \b5\d\d\b.*\b(error|gateway|unavailable|timeout)\b   # "502 Bad Gateway", "HTTP 500 ... error"
      | \b(server\ error|bad\ gateway|service\ unavailable|gateway\ time-?out)\b
      | \bstatus:\s*5\d\d\b                                  # octokit's own HttpError shape
      | \bHTTP\ 5\d\d\b
      | could\ not\ resolve\ host
      | connection\ (reset|refused|timed\ out)
      | \bthe\ remote\ end\ hung\ up\b
      | \bssl_read\b | \btls\ handshake\b
      | \btimed\ out\b
      | (secondary\ )?rate\ limit
      | \btemporary\ failure\ in\ name\ resolution\b
      | cannot\ lock\ ref\b                                  # sibling worktree fetch race
    )""",
    re.IGNORECASE | re.VERBOSE,
)

#: Growth of the pause between attempts, in seconds. A 502 during a
#: GitHub incident does not clear in a millisecond, and hammering it is
#: what a secondary rate limit exists to punish.
_BACKOFF_SECONDS = (2.0, 5.0, 12.0, 30.0)


def is_transient(code: int, stdout: str, stderr: str) -> bool:
    """Whether this failure is worth a second attempt.

    Reads `stderr` and the exit code, never `stdout`. The distinction is
    load-bearing rather than tidy: a test suite whose own output mentions
    a 502, or a `gh api` response body quoting one, is not this process
    failing to reach GitHub, and matching the payload would retry a
    perfectly conclusive failure. A command that FAILED while talking to
    GitHub says so on the failure channel.
    """
    if code == 0:
        return False
    if code in TRANSIENT_EXIT_CODES:
        return True
    return bool(_TRANSIENT_RE.search(stderr or ""))


#: Lines a network git call prints around its real answer: ssh's
#: known-hosts notice ahead of it, git's own advice after it.
_NOISE_RE = re.compile(r"^(Warning: Permanently added .*|hint:.*)$", re.MULTILINE)


#: Lines that name why a git call failed: a refused ref (` ! [rejected]`,
#: ` ! [remote rejected]`) and git's own `error:`/`fatal:`.
_CAUSE_RE = re.compile(r"^\s*(?:!\s|error:|fatal:)")


def brief(err: str, limit: int) -> str:
    """`err` as a reason of at most `limit` characters: noise dropped, the
    lines naming the cause first, the rest after in their own order.

    A reason is often read by its first line alone (a run summary, a
    grep). project-d pr-20 (2026-09-23) held the `[rejected] ...
    (non-fast-forward)` line, but its first line was ssh's known-hosts
    warning, and with that dropped it would have been `To <remote>`."""
    lines = [line for line in _NOISE_RE.sub("", err).splitlines() if line.strip()]
    causes = [line for line in lines if _CAUSE_RE.match(line)]
    rest = [line for line in lines if not _CAUSE_RE.match(line)]
    return "\n".join(line.strip() for line in causes + rest)[:limit]


def _once(cmd: list[str], workdir: Path, timeout: int) -> tuple[int, str, str]:
    # `errors="replace"`: a file that is not UTF-8 (a Latin-1 source copied
    # verbatim, project-d plan 08 PR 1) reaches git's output as text --
    # a strict decode raises past every caller's failure handling. A caller
    # that needs the exact bytes reads them as bytes (`plan_doc.blob_bytes`).
    try:
        p = subprocess.run(
            cmd, cwd=str(workdir), capture_output=True, text=True, errors="replace", timeout=timeout,
        )
    except FileNotFoundError:
        return 127, "", f"{cmd[0]}: not found on PATH"
    except subprocess.TimeoutExpired:
        return 124, "", f"{' '.join(cmd)}: timed out after {timeout}s"
    except OSError as exc:
        return 1, "", str(exc)
    return p.returncode, p.stdout, p.stderr


def run(
    cmd: list[str], workdir: Path, *, timeout: int = 300, retries: int = 0,
) -> tuple[int, str, str]:
    """Run `cmd`, optionally re-attempting a TRANSIENT failure.

    `retries` is the number of EXTRA attempts, so the default 0 is exactly
    the single-shot behaviour every caller had before this parameter
    existed. A non-transient failure returns immediately however many
    retries were allowed -- a rejected push reproduces exactly, and a
    second attempt only spends the wall clock a stall budget is measured
    in.

    Exhaustion returns the LAST attempt's result unchanged, never a
    wrapper: whatever reads this failure -- a console line, a fix prompt --
    must read what the tool actually said.
    """
    for attempt in range(retries + 1):
        code, out, err = _once(cmd, workdir, timeout)
        if code == 0 or attempt == retries or not is_transient(code, out, err):
            return code, out, err
        time.sleep(_BACKOFF_SECONDS[min(attempt, len(_BACKOFF_SECONDS) - 1)])
    raise AssertionError("unreachable")  # pragma: no cover
