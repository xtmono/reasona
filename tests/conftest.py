import shutil
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
# The packaged copy, not `.reasona/prompts/` -- that directory no longer
# ships `rust-dev`/`python-dev` at all now that `prompt_profile.resolve_prompt()`
# falls back to the packaged layer for both (see `reasona/prompt_profile.py`'s
# own module docstring). Same content either way: this repo's own project
# layer used to BE the packaged default's source, and now the packaged copy
# is the one write-once source of truth.
REPO_PROMPTS = REPO_ROOT / "reasona" / "reference" / "prompts"


@pytest.fixture(autouse=True)
def _no_auto_dashboard(monkeypatch):
    """`run-plan`/`make-plan` auto-start a live dashboard (a real socket
    bind, on a background thread) by default -- never wanted while running
    the test suite, which calls `cli.main(["run-plan", ...])`/
    `cli.main(["make-plan", ...])` dozens of times and would otherwise
    leak daemon threads and bound sockets (incrementing ports) across the
    whole run.

    Stubs `dashboard_server.start_background()` itself, one level below
    `cli._maybe_start_dashboard()` -- that keeps the CLI's own wiring
    (the `--no-dashboard` check, the try/except around a bind failure,
    the "dashboard live at ..." line) exercised by every run-plan/
    make-plan test as normal, real coverage of it lives in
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


@pytest.fixture
def rust_dev_prompts(tmp_path):
    """Seed `<tmp_path>/.reasona/prompts/rust-dev/` from the packaged copy.

    `prompt_profile.resolve_prompt()` now falls back to a packaged
    `rust-dev`/`python-dev` layer on its own, so a bare `tmp_path` repo no
    longer strictly needs this to resolve prompts at all -- but tests keep
    asking for it anyway, to pin against the project layer explicitly
    (isolated from whatever the packaged layer happens to contain at test
    time) rather than depend on an install-time fallback implicitly.

    Copies the REAL files rather than writing stubs so assertions about
    prompt content (e.g. that a bounded recheck carries the confirm+
    regression contract from `recheck.md`) test the prompts actually
    shipped, not a fixture's paraphrase of them.
    """
    dest = tmp_path / ".reasona" / "prompts"
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(REPO_PROMPTS, dest)
    return dest / "rust-dev"
