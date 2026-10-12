import sys

import pytest

from reasona import _shell


# --- is_transient(): what deserves a second attempt -----------------------------


@pytest.mark.parametrize("code, out, err", [
    (1, "", "HttpError: Server Error, status: 502"),
    (1, "", "gh: Bad Gateway (HTTP 502)"),
    (1, "", "error: RPC failed; HTTP 500 curl 22"),
    (1, "", "fatal: unable to access 'https://github.com/x/y.git/': Could not resolve host: github.com"),
    (1, "", "ssh: connect to host github.com port 22: Connection timed out"),
    (1, "", "fatal: the remote end hung up unexpectedly"),
    (1, "", "OpenSSL SSL_read: Connection reset by peer, errno 54"),
    (1, "", "You have exceeded a secondary rate limit. Please wait a few minutes"),
    (124, "", "gh pr view: timed out after 30s"),
])
def test_a_failure_the_network_caused_is_transient(code, out, err):
    assert _shell.is_transient(code, out, err) is True


def test_a_sibling_worktrees_fetch_race_is_transient():
    """Two units' own `git fetch origin` (sibling worktrees sharing one
    `.git`) can race to update `refs/remotes/origin/main` at the same
    instant; the loser gets this ref-lock error, not a network failure --
    but it clears itself as soon as the winner's fetch finishes, same as
    a network blip does."""
    err = "error: cannot lock ref 'refs/remotes/origin/main': is at abc123 but expected def456"
    assert _shell.is_transient(1, "", err) is True


@pytest.mark.parametrize("code, out, err", [
    (0, "ok", ""),
    (1, "", "pull request already exists for branch"),
    (1, "", "error: failed to push some refs -- updates were rejected"),
    (1, "", "GraphQL: Could not resolve to a PullRequest with the number of 999"),
    (127, "", "gh: not found on PATH"),
    (1, "", "no such file or directory"),
])
def test_a_failure_the_repository_caused_is_not_transient(code, out, err):
    """A rejected push, a missing PR and a missing binary all reproduce
    exactly on a second attempt. Retrying them spends the wall clock the
    stall budget is measured in and changes nothing."""
    assert _shell.is_transient(code, out, err) is False


def test_a_502_inside_ordinary_output_is_not_read_as_transient():
    """`is_transient` reads the FAILURE channel, not the payload. A test
    suite whose own output mentions a 502, or a `gh api` response body
    quoting one, is not this process failing to reach GitHub."""
    assert _shell.is_transient(0, "test_http_502_is_retried ... ok", "") is False
    assert _shell.is_transient(1, "HttpError: Server Error, status: 502", "") is False


# --- run(retries=N): opt-in, never automatic ------------------------------------


class _Runner:
    """Scripted `subprocess.run` stand-in: pops one (rc, out, err) per call
    and records the calls it received."""

    def __init__(self, script):
        self.script = list(script)
        self.calls = []

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        rc, out, err = self.script.pop(0)
        return type("P", (), {"returncode": rc, "stdout": out, "stderr": err})()


def _patch(monkeypatch, runner):
    monkeypatch.setattr(_shell.subprocess, "run", runner)
    monkeypatch.setattr(_shell.time, "sleep", lambda _s: None)


def test_a_transient_failure_is_retried_up_to_the_callers_limit(monkeypatch, tmp_path):
    r = _Runner([(1, "", "HTTP 502"), (1, "", "HTTP 502"), (0, "done", "")])
    _patch(monkeypatch, r)
    code, out, _ = _shell.run(["gh", "pr", "view"], tmp_path, retries=2)
    assert (code, out) == (0, "done")
    assert len(r.calls) == 3


def test_retries_are_opt_in_so_an_unmarked_call_still_fails_once(monkeypatch, tmp_path):
    """Retrying every call would double-submit the mutating ones. A call
    site asks for retries when it knows repeating it is safe."""
    r = _Runner([(1, "", "HTTP 502")])
    _patch(monkeypatch, r)
    code, _, _ = _shell.run(["gh", "pr", "create"], tmp_path)
    assert code == 1
    assert len(r.calls) == 1


def test_a_non_transient_failure_is_not_retried_even_when_retries_are_allowed(monkeypatch, tmp_path):
    r = _Runner([(1, "", "updates were rejected")])
    _patch(monkeypatch, r)
    code, _, err = _shell.run(["git", "push"], tmp_path, retries=3)
    assert code == 1
    assert "rejected" in err
    assert len(r.calls) == 1  # reproduces exactly; a second attempt is dead weight


def test_exhausting_the_retries_returns_the_last_failure_unchanged(monkeypatch, tmp_path):
    """The caller still sees the real error text, not a wrapper. Whatever
    reads this failure -- a console line, a fix prompt -- must read what
    the tool actually said."""
    r = _Runner([(1, "", "HTTP 502 a"), (1, "", "HTTP 502 b")])
    _patch(monkeypatch, r)
    code, _, err = _shell.run(["gh", "pr", "view"], tmp_path, retries=1)
    assert (code, err) == (1, "HTTP 502 b")
    assert len(r.calls) == 2


def test_backoff_grows_between_attempts(monkeypatch, tmp_path):
    """A 502 during a GitHub incident does not clear in a millisecond, and
    hammering it is what a secondary rate limit is for."""
    slept = []
    r = _Runner([(1, "", "HTTP 502"), (1, "", "HTTP 502"), (0, "", "")])
    monkeypatch.setattr(_shell.subprocess, "run", r)
    monkeypatch.setattr(_shell.time, "sleep", slept.append)
    _shell.run(["gh", "pr", "view"], tmp_path, retries=2)
    assert len(slept) == 2
    assert slept[1] > slept[0]


_REJECTED_PUSH = (
    "Warning: Permanently added 'github.com' (ED25519) to the list of known hosts.\n"
    "To github.com:org/project-d.git\n"
    " ! [rejected]        HEAD -> issue/43-driver-license-kr (non-fast-forward)\n"
    "error: failed to push some refs to 'github.com:org/project-d.git'\n"
    "hint: Updates were rejected because the tip of your current branch is behind\n"
    "hint: its remote counterpart. If you want to integrate the remote changes,\n"
    "hint: use 'git pull' before pushing again.\n"
)


def test_brief_drops_the_ssh_warning_and_git_hints():
    got = _shell.brief(_REJECTED_PUSH, 200)
    assert "[rejected]" in got and "non-fast-forward" in got
    assert "Permanently added" not in got and "hint:" not in got
    assert len(got) <= 200


def test_brief_puts_the_rejection_on_the_first_line():
    """project-d pr-20 (2026-09-23): the blocked reason held the
    `[rejected] ... (non-fast-forward)` line, but a reader shown its first
    line saw the SSH warning, and once that was dropped, the remote URL."""
    first = _shell.brief(_REJECTED_PUSH, 200).splitlines()
    assert first[0].startswith("! [rejected]")
    assert first[1].startswith("error: failed to push")
    assert first[2] == "To github.com:org/project-d.git"


def test_brief_leaves_a_plain_error_as_it_was():
    assert _shell.brief("  fatal: not a git repository\n", 200) == "fatal: not a git repository"


def test_brief_still_caps_at_the_limit():
    assert _shell.brief("x" * 500, 160) == "x" * 160


# --- run(): output that is not UTF-8 ---------------------------------------------


def test_output_that_is_not_utf8_is_read_without_raising(tmp_path):
    """`git diff` of a Latin-1 file (project-d plan 08 PR 1): the byte
    that is not UTF-8 becomes U+FFFD, and the valid UTF-8 around it --
    Korean included -- is kept as it was."""
    emit = "import sys; sys.stdout.buffer.write(b'-caf\\xa0e\\n' + '+한글\\n'.encode())"

    code, out, _ = _shell.run([sys.executable, "-c", emit], tmp_path)

    assert code == 0
    assert out == "-caf\ufffde\n+한글\n"


def test_utf8_output_is_read_unchanged(tmp_path):
    code, out, _ = _shell.run([sys.executable, "-c", "print('한글 줄')"], tmp_path)

    assert (code, out) == (0, "한글 줄\n")
