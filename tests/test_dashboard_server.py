import json
import socket
import threading
import urllib.error
import urllib.request

import pytest

from reasona import dashboard_server, ledger
from reasona.dashboard_server import _display_host, run_dashboard, start_background

PLAN = """\
---
plan: sample
pr_units:
  - index: 1
    title: "shared contract"
    files: [src/a.py]
---

## PR 1: shared contract

- [ ] do it
"""


@pytest.fixture
def server_url(tmp_path):
    """Runs `run_dashboard` on an OS-assigned port (0) in a background
    thread, yields its URL, and shuts it down afterward. `open_browser`
    stays off -- a test run must never pop a real browser window."""
    started = threading.Event()
    holder = {}

    def target():
        import reasona.dashboard_server as mod
        from http.server import ThreadingHTTPServer

        orig = ThreadingHTTPServer

        class RecordingServer(orig):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                holder["server"] = self
                started.set()

        mod.ThreadingHTTPServer = RecordingServer
        try:
            run_dashboard(tmp_path, "sample", PLAN, host="127.0.0.1", port=0, open_browser=False)
        finally:
            mod.ThreadingHTTPServer = orig

    t = threading.Thread(target=target, daemon=True)
    t.start()
    started.wait(timeout=5)
    server = holder["server"]
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    t.join(timeout=5)


def test_index_serves_html(server_url):
    with urllib.request.urlopen(server_url) as resp:
        assert resp.status == 200
        assert "text/html" in resp.headers["Content-Type"]
        body = resp.read().decode("utf-8")
    assert "<html" in body
    assert "/api/state" in body


def test_api_state_serves_the_plans_units_as_json(server_url):
    with urllib.request.urlopen(server_url + "api/state") as resp:
        assert resp.status == 200
        assert "application/json" in resp.headers["Content-Type"]
        data = json.loads(resp.read())
    assert data["plan_name"] == "sample"
    assert [u["index"] for u in data["units"]] == ["1"]
    assert data["units"][0]["status"] == "pending"


def test_api_state_reflects_ledger_changes_live(tmp_path, server_url):
    ledger.mark_unit_terminal(tmp_path, "sample", "pr-1", status="shipped", reason="clean")
    with urllib.request.urlopen(server_url + "api/state") as resp:
        data = json.loads(resp.read())
    assert data["units"][0]["status"] == "shipped"


def test_unknown_path_is_404(server_url):
    with pytest.raises(urllib.error.HTTPError) as exc_info:
        urllib.request.urlopen(server_url + "nope")
    assert exc_info.value.code == 404


# ---- mode="refine-plan" -- the single dev<->review loop, no PR units --------


@pytest.fixture
def refine_plan_server_url(tmp_path):
    """Same shape as `server_url`, but serving `mode="refine-plan"` against a
    DRAFT plan document with no PR units at all -- the plan text is never
    parsed in this mode, so it need not even be manifest-shaped."""
    started = threading.Event()
    holder = {}

    def target():
        import reasona.dashboard_server as mod
        from http.server import ThreadingHTTPServer

        orig = ThreadingHTTPServer

        class RecordingServer(orig):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                holder["server"] = self
                started.set()

        mod.ThreadingHTTPServer = RecordingServer
        try:
            run_dashboard(tmp_path, "draft", "# just a draft\n", host="127.0.0.1", port=0, open_browser=False, mode="refine-plan")
        finally:
            mod.ThreadingHTTPServer = orig

    t = threading.Thread(target=target, daemon=True)
    t.start()
    started.wait(timeout=5)
    server = holder["server"]
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    t.join(timeout=5)


def test_refine_plan_mode_serves_refine_plan_state(refine_plan_server_url):
    with urllib.request.urlopen(refine_plan_server_url + "api/state") as resp:
        data = json.loads(resp.read())
    assert data["mode"] == "refine-plan"
    assert data["plan_name"] == "draft"
    assert data["started"] is False


def test_refine_plan_mode_reflects_a_live_state_json(tmp_path, refine_plan_server_url):
    from reasona.plan import state as plan_state

    rundir = tmp_path / ".reasona" / "log" / "plan" / "draft"
    st = plan_state.State(plan_file="draft.md", repo_root=str(tmp_path), plan_name="draft", max_cycles=8, cycle=3, phase="final", verdict="PASS")
    plan_state.save(st, rundir / "state.json")

    with urllib.request.urlopen(refine_plan_server_url + "api/state") as resp:
        data = json.loads(resp.read())
    assert data["started"] is True
    assert data["cycle"] == 3
    assert data["phase"] == "final"


# ---- start_background() -- run-plan/refine-plan's own auto-start path -------


def test_display_host_uses_the_lan_ip_for_every_interface_binds(monkeypatch):
    monkeypatch.setattr(dashboard_server, "_lan_ip", lambda: "192.168.1.42")
    assert _display_host("0.0.0.0") == "192.168.1.42"
    assert _display_host("::") == "192.168.1.42"
    assert _display_host("127.0.0.1") == "127.0.0.1"
    assert _display_host("192.168.1.5") == "192.168.1.5"


def test_display_host_falls_back_to_localhost_when_no_lan_ip_is_found(monkeypatch):
    monkeypatch.setattr(dashboard_server, "_lan_ip", lambda: None)
    assert _display_host("0.0.0.0") == "localhost"


def test_lan_ip_returns_a_real_looking_address_or_none():
    ip = dashboard_server._lan_ip()
    assert ip is None or ip.count(".") == 3


def test_start_background_returns_immediately_and_serves_on_a_daemon_thread(tmp_path):
    server, url = start_background(tmp_path, "sample", PLAN, host="127.0.0.1", port=0)
    try:
        assert url.startswith("http://127.0.0.1:")
        with urllib.request.urlopen(url + "api/state") as resp:
            assert resp.status == 200
    finally:
        server.shutdown()


def test_start_background_increments_the_port_when_the_first_is_taken(tmp_path):
    blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    taken_port = blocker.getsockname()[1]
    try:
        server, url = start_background(tmp_path, "sample", PLAN, host="127.0.0.1", port=taken_port)
        try:
            assert server.server_port != taken_port
            assert url == f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
    finally:
        blocker.close()
