"""A local, read-only HTTP server exposing a `dashboard_state` snapshot as
JSON, plus the static page (`reasona/dashboard/index.html`) that polls
it and renders it -- `reasona dashboard`'s whole implementation, and
(`start_background()`) the same server `run-plan`/`refine-plan` launch on
their own so an operator gets the GUI without a second command.

Two modes, one server: `mode="run-plan"` (default) serves `collect_state()`
-- the PR-unit dependency graph -- and `mode="refine-plan"` serves
`collect_refine_plan_state()` -- the single dev<->review convergence loop's
cycle/verdict/timeline, since that half has no PR-unit graph of its own.
`cli.py`'s `_cmd_dashboard()`/`_maybe_start_dashboard()` pick the mode;
`index.html` reads it back off every `/api/state` response and switches
its own render accordingly.

Stdlib `http.server` only, no new dependency: this is a local dev-loop
convenience for one operator watching their own run, not a service.
`console.py`'s stderr progress lines keep working unchanged alongside it
-- this is an alternative view of the same sources, not a replacement.
"""

from __future__ import annotations

import json
import socket
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from reasona.dashboard_state import collect_refine_plan_state, collect_state

_INDEX_HTML = resources.files("reasona.dashboard").joinpath("index.html").read_text(encoding="utf-8")

#: How many consecutive ports past the requested one `_bind()` tries before
#: giving up -- `run-plan --job N` launching several plans against the same
#: workdir/host in quick succession is the realistic case for the starting
#: port already being taken, not an unbounded pile-up of dashboards.
_MAX_PORT_ATTEMPTS = 50


def _make_handler(workdir: Path, plan_name: str, plan_text: str, mode: str = "run-plan") -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            # Quiet -- an access log line per poll (this page fetches
            # /api/state every second) would drown console.py's own
            # progress output on the same terminal.
            pass

        def _send(self, status: int, content_type: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802 -- BaseHTTPRequestHandler's own naming
            if self.path in ("/", "/index.html"):
                self._send(200, "text/html; charset=utf-8", _INDEX_HTML.encode("utf-8"))
            elif self.path == "/api/state":
                try:
                    if mode == "refine-plan":
                        data = collect_refine_plan_state(workdir, plan_name)
                    else:
                        data = collect_state(workdir, plan_name, plan_text)
                except Exception as exc:  # noqa: BLE001 -- a poll failing must not kill the server
                    self._send(500, "application/json; charset=utf-8",
                               json.dumps({"error": str(exc)}).encode("utf-8"))
                    return
                self._send(200, "application/json; charset=utf-8", json.dumps(data).encode("utf-8"))
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")

    return Handler


def _bind_handler(host: str, port: int, handler_cls: type[BaseHTTPRequestHandler]) -> ThreadingHTTPServer:
    """Bind starting at `port`, incrementing on `OSError` (address already
    in use -- the realistic case: a leftover dashboard from an earlier
    run, or a second run-plan/refine-plan against the same host/port) up to
    `_MAX_PORT_ATTEMPTS` times. `port=0` (an explicit OS-assigned port,
    used by this project's own tests) always succeeds on the first try and
    never engages the retry loop.

    References `ThreadingHTTPServer` as this module's own global rather
    than a bound default so tests that monkeypatch
    `dashboard_server.ThreadingHTTPServer` (to record the instance) keep
    working unchanged.
    """
    last_exc: OSError | None = None
    for candidate in range(port, port + _MAX_PORT_ATTEMPTS):
        try:
            return ThreadingHTTPServer((host, candidate), handler_cls)
        except OSError as exc:
            last_exc = exc
    raise OSError(f"could not bind {host}:{port}-{port + _MAX_PORT_ATTEMPTS - 1}") from last_exc


def _lan_ip() -> str | None:
    """Best-effort outbound-facing IP address for this machine.

    Opens no real connection -- `connect()` on a UDP socket only asks the
    OS to pick the local address it would route a packet to `8.8.8.8`
    through, so nothing is actually sent and this works even with no
    internet access as long as SOME network interface has a route. Only a
    fully offline machine (no interface at all) fails, in which case
    there is no LAN-reachable address to print anyway.
    """
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return None
    finally:
        sock.close()


def _display_host(host: str) -> str:
    """`0.0.0.0`/`::` (the default `run-plan`/`refine-plan` auto-start binds,
    "every interface, reachable from the LAN") are not themselves valid
    URLs to click -- the printed link uses this machine's own
    LAN-facing IP address instead, so the URL actually works from
    another machine on the network (the whole point of binding every
    interface rather than just loopback), not only from the machine the
    command ran on. Falls back to `localhost` only when no such address
    could be determined (offline, no network interface)."""
    if host not in ("0.0.0.0", "::"):
        return host
    return _lan_ip() or "localhost"


def run_dashboard(
    workdir: str | Path, plan_name: str, plan_text: str, *,
    host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True, mode: str = "run-plan",
) -> None:
    """Serve until interrupted. `plan_text` is read once, at startup -- a
    plan's units/depends_on are fixed for the life of a run (only the
    ledger, re-read on every `/api/state` poll, actually changes), the
    same "read the plan once" assumption `run-plan` itself makes. Ignored
    entirely in `mode="refine-plan"` (that mode has no PR units to parse).
    """
    workdir = Path(workdir)
    handler = _make_handler(workdir, plan_name, plan_text, mode=mode)
    server = _bind_handler(host, port, handler)
    url = f"http://{_display_host(host)}:{server.server_port}/"
    print(f"reasona dashboard: {url}", flush=True)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def start_background(
    workdir: str | Path, plan_name: str, plan_text: str, *,
    host: str = "0.0.0.0", port: int = 8765, mode: str = "run-plan",
) -> tuple[ThreadingHTTPServer, str]:
    """Start the dashboard on a background daemon thread and return
    immediately -- `run-plan`/`refine-plan` call this themselves so an
    operator gets the live GUI alongside `console.py`'s own stderr
    progress, without a second `reasona dashboard` invocation in
    another terminal.

    A daemon thread: the dashboard's lifetime is tied to the CLI
    process's own -- it never keeps `run-plan`/`refine-plan` alive past the
    run it was launched alongside, and needs no explicit shutdown call on
    the CLI's own exit path.

    Defaults to `0.0.0.0` (every interface, not just loopback) since the
    point of auto-starting this is to make the GUI reachable without any
    extra setup -- including from another machine on the same network --
    matching what an operator asked for when they turned this on; pass
    `host="127.0.0.1"` back for loopback-only. Returns the bound server
    (for an explicit `.shutdown()` if a caller ever wants one) and the
    URL to print.
    """
    workdir = Path(workdir)
    handler = _make_handler(workdir, plan_name, plan_text, mode=mode)
    server = _bind_handler(host, port, handler)
    url = f"http://{_display_host(host)}:{server.server_port}/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, url
