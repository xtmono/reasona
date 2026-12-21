import os
import shutil
import subprocess
from pathlib import Path

import pytest


def _drop_repo_git_env() -> None:
    """Clear the variables that pin git to one repository, as git itself
    does before a hook (`git rev-parse --local-env-vars`).

    `git rebase -x` and hooks export the repository's own GIT_DIR, and a
    fixture's `git init`/`git commit` in its tmp directory then ran against
    that repository: reasona's `.git/config` got `core.bare = true` and a
    test identity. Done at import, ahead of every fixture of any scope."""
    clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    names = subprocess.run(
        ["git", "rev-parse", "--local-env-vars"], env=clean, capture_output=True, text=True, check=True,
    ).stdout.split()
    for name in names:
        os.environ.pop(name, None)


_drop_repo_git_env()

REPO_ROOT = Path(__file__).resolve().parent.parent


#: An open-decisions section whose entry names the `escalated:` tag in its
#: prose only. Neither reader of the tag may count it as an escalation.
ESCALATED_IN_PROSE_SECTION = """## Open decisions (human)

- [key: legacy-signature-keys] What happens to an entry whose name is already a signature?
  - Options: (i) read `[sig: ...]` when present and fall back to `[key: ...]` · (ii) require
    `[sig: ...]` on every `escalated:` entry and report a missing one as a plan-format defect
  - Default if unresolved: (ii)
  - decided: (ii), and the report WARNS rather than blocks.
"""


def out_for_log(log_path: Path) -> Path:
    """The `.out` path belonging to the SAME dispatch as `log_path`, under
    the phase-first scheme's own `<prefix>-log_<model>.log` /
    `<prefix>-out_<model>.txt` shapes -- both share one `<prefix>`.

    A test double that only ever sees `log_path` (a real
    `agent_dispatch.run_role()` fake's own kwarg) writes its answer here,
    so it lands on the path `pr_cycle.run_role()`/`plan.orchestrate.
    dispatch_role()` actually read (`build_group().out`) rather than on a
    name derived from the log's own. Lives in `tests/conftest.py` because
    all three files that need it -- `tests/test_pr_cycle.py`,
    `tests/test_bounded_recheck.py` and `tests/plan/test_orchestrate.py`
    (`tests/plan/` has no conftest of its own) -- would otherwise each
    carry the same transform, and a rename of the artifact markers would
    then have to find every copy.
    """
    stem = log_path.name.removesuffix(".log")
    prefix, _, model = stem.rpartition("-log_")
    return log_path.parent / f"{prefix}-out_{model}.txt"


def write_result_log(log_path: Path, text: str) -> None:
    """What a fake `agent_dispatch.run_role()` writes so `text` becomes the
    dispatch's final answer -- a minimal claude-shaped stream-json log whose
    `type: "result"` event carries it.

    The LOG is what matters for a registered adapter: `pr_cycle.run_role()`
    extracts every such role's answer straight from it
    (`provider.extract_result()`) and writes the extraction out itself,
    rather than waiting on a file the role was told to write. A double that
    puts its answer only in the `.out` file leaves the log unparseable, and
    the review loop then burns its whole inconclusive-retry budget on "no
    extractable final answer" while still passing any assertion that only
    needs a row to exist.

    `out_for_log()` is written too, for a double naming an adapter nobody
    registered (`tests/test_bounded_recheck.py`'s own `"kilo"` fixture):
    `_provider_or_none()` returns `None` there, so `run_role()` falls back
    to the pre-extraction file-wait. Harmless for a registered adapter --
    that path never reads the direct write at all.
    """
    import json

    log_path.write_text(json.dumps({"type": "result", "result": text}) + "\n")
    out_for_log(log_path).write_text(text)


@pytest.fixture(autouse=True)
def _no_auto_dashboard(monkeypatch):
    """`run-plan`/`refine-plan` auto-start a live dashboard (a real socket
    bind, on a background thread) by default -- never wanted while running
    the test suite, which calls `cli.main(["run-plan", ...])`/
    `cli.main(["refine-plan", ...])` dozens of times and would otherwise
    leak daemon threads and bound sockets (incrementing ports) across the
    whole run.

    Stubs `dashboard_server.start_background()` itself, one level below
    `cli._maybe_start_dashboard()` -- that keeps the CLI's own wiring
    (the `--no-dashboard` check, the try/except around a bind failure,
    the "dashboard live at ..." line) exercised by every run-plan/
    refine-plan test as normal, real coverage of it lives in
    `tests/test_cli_dashboard_autostart.py`, which re-patches this same
    seam to assert on the call.
    """
    import reasona.dashboard_server as dashboard_server_mod
    monkeypatch.setattr(dashboard_server_mod, "start_background", lambda *a, **kw: (None, "http://stub.invalid/"))


@pytest.fixture(autouse=True)
def _no_leaked_limit_flag_pins():
    """`cli._pin_limit_flags()` writes this process's `--<key>` overrides
    into `config_file`, where they outlive the call that set them -- which
    is right for a real process and wrong for a test suite that runs many
    command lines in one. Cleared around every test so a pin cannot leak
    into the next one and silently cap it."""
    from reasona import config_file

    config_file.clear_flag_pins()
    yield
    config_file.clear_flag_pins()


@pytest.fixture(autouse=True)
def _isolated_provider_config_roots(monkeypatch, tmp_path_factory):
    """`ClaudeProvider`/`CodexProvider.session_exists()`
    (docs/plans/09-session-liveness.md PR 2) read `$CLAUDE_CONFIG_DIR`/
    `$CODEX_HOME` to find a tool's own local conversation store. Left
    unset, both fall back to this MACHINE's real `~/.claude`/`~/.codex` --
    so a test with no opinion about the probe at all (most of
    `resolve_session()`'s own suite) could still have it walk the
    developer's actual conversation history and answer PRESENT/ABSENT off
    whatever happens to be on disk, rather than NOT_KNOWN (no config root
    for this test), the one answer a hermetic test with no session files
    of its own must always get. Pointed at a fresh empty directory per
    test instead; a test that wants a real layout sets these itself, ON
    TOP of this fixture, since `monkeypatch.setenv()` from a later fixture
    or the test body overrides what this one set first."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path_factory.mktemp("claude-config-root")))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path_factory.mktemp("codex-config-root")))


@pytest.fixture
def fresh_stop(monkeypatch):
    """`agent.runner`'s stop state, isolated per test, so a test that sends
    reasona a stop signal leaves later tests able to start a process."""
    import threading

    from reasona.agent import runner

    monkeypatch.setattr(runner, "_live", set())
    monkeypatch.setattr(runner, "_stopping", threading.Event())


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    """Shortens the waits a test would otherwise sit through in full.

    A timed-out child's group gets SIGTERM, then the whole kill grace
    before SIGKILL (2 s each), and a failed dispatch waits the retry
    backoff before its next attempt (2 s each). A test that measures one
    of these waits sets its own value."""
    from reasona.agent import dispatch, runner

    monkeypatch.setattr(runner, "_KILL_GRACE", 0.2)
    monkeypatch.setattr(dispatch, "RETRY_BACKOFF_SECONDS", 0)

@pytest.fixture(autouse=True)
def _no_developer_global_config(monkeypatch, tmp_path_factory):
    """`cli.main()` applies the global `reasona.yml`'s `env:` to
    `os.environ`, where `monkeypatch` cannot undo it. A test reads a global
    file only when it writes one."""
    from reasona import config_file

    monkeypatch.setattr(
        config_file, "GLOBAL_CONFIG_PATH", tmp_path_factory.mktemp("global-config") / "reasona.yml",
    )


@pytest.fixture
def pr_issue_on(_no_developer_global_config):
    """`pr: issue: true` in this test's global `reasona.yml`: every PR gets an
    issue of its own, an `issue/<N>-<slug>` branch and a closing `Closes #N`.
    Off is the default, so a test of that path asks for it."""
    from reasona import config_file

    config_file.GLOBAL_CONFIG_PATH.write_text("pr:\n  issue: true\n", encoding="utf-8")


@pytest.fixture(autouse=True)
def _no_live_settings():
    """`cli.main()` starts `read_only_paths:` and `env:` for the whole
    process; each test starts with neither and leaves neither behind."""
    from reasona import env_section, role_preamble

    role_preamble.READ_ONLY.start(None)
    env_section.apply(None)
    yield
    role_preamble.READ_ONLY.start(None)
    env_section.apply(None)


#: What `gh` does inside the suite: fail at once, the way the real binary
#: fails in a tmp repository with no GitHub remote.
_GH_STUB = """#!/bin/sh
echo "gh: not available in the test suite (tests/conftest.py)" >&2
exit 1
"""


@pytest.fixture(scope="session")
def _gh_stub_dir(tmp_path_factory):
    stub_dir = tmp_path_factory.mktemp("gh-stub")
    gh = stub_dir / "gh"
    gh.write_text(_GH_STUB)
    gh.chmod(0o755)
    return stub_dir


@pytest.fixture(autouse=True)
def _no_real_gh(monkeypatch, _gh_stub_dir):
    """Put a failing `gh` first on PATH. Code paths no test stubs reached
    the developer's real `gh` about 490 times a run (`gh pr list`, `gh pr
    view`), each a real process start and, given a GitHub remote, a real
    API call. A test that needs `gh` stubs the call site or puts its own
    `gh` on PATH, which overrides this one."""
    monkeypatch.setenv("PATH", f"{_gh_stub_dir}{os.pathsep}{os.environ.get('PATH', '')}")


@pytest.fixture(scope="session")
def _test_git_config(tmp_path_factory):
    """One git configuration for the whole suite: a test identity and nothing
    else. No default branch name, so a test that needs `main` says so."""
    home = tmp_path_factory.mktemp("git-home")
    config = home / "gitconfig"
    config.write_text(
        "[user]\n\tname = Test\n\temail = test@example.invalid\n"
        "[advice]\n\tdefaultBranchName = false\n"
    )
    return home


@pytest.fixture(autouse=True)
def _hermetic_git(monkeypatch, _test_git_config):
    """Hide this machine's own git configuration from every test: the global
    file, the system file and the XDG one, global excludes included. A test
    otherwise passes on a machine whose configuration happens to cover its
    gap and fails on another. Measured: a global excludes file listing
    `.reasona/` and macOS's system `init.defaultBranch = main` kept seven
    tests green on a developer machine that failed on a fresh Linux runner."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(_test_git_config / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(_test_git_config))


@pytest.fixture
def rust_dev_prompts(tmp_path):
    """Seed `<tmp_path>/.reasona/prompts/rust-dev/` with the packaged prompts.

    `prompt_profile.resolve_prompt()` falls back to the packaged layer on
    its own, so a bare `tmp_path` repo does not strictly need this to
    resolve prompts -- but tests keep asking for it, to pin against the
    project layer explicitly rather than depend on an install-time fallback
    implicitly.

    Writes the REAL prompts, rendered as a run would receive them, rather
    than stubs, so assertions about prompt content (e.g. that a bounded
    recheck carries the confirm+regression contract) test the prompts
    actually shipped, not a fixture's paraphrase of them.
    """
    from reasona import prompt_profile

    dest = tmp_path / ".reasona" / "prompts" / "rust-dev"
    dest.mkdir(parents=True, exist_ok=True)
    for role in prompt_profile._packaged_profiles()["rust-dev"]:
        (dest / f"{role}.md").write_text(prompt_profile._packaged_prompt(role, "rust-dev"), encoding="utf-8")
    return dest
