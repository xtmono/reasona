"""A local, read-only HTTP server exposing a `dashboard_state` snapshot as
JSON, plus the static page (`reasona/dashboard/index.html`) that polls
it and renders it -- `reasona dashboard`'s whole implementation.

Two modes, one server: `mode="run-plan"` (default) serves `collect_state()`
-- the PR-unit dependency graph -- and `mode="make-plan"` serves
`collect_make_plan_state()` -- the single dev<->review convergence loop's
cycle/verdict/timeline, since that half has no PR-unit graph of its own.
`cli.py`'s `_cmd_dashboard()` picks the mode; `index.html` reads it back
off every `/api/state` response and switches its own render accordingly.

Stdlib `http.server` only, no new dependency: this is a local dev-loop
convenience for one operator watching their own run, not a service.
`console.py`'s stderr progress lines keep working unchanged alongside it
-- this is an alternative view of the same sources, not a replacement.
"""

from __future__ import annotations

import json
import threading
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib import resources
from pathlib import Path

from reasona.dashboard_state import collect_make_plan_state, collect_state

_INDEX_HTML = resources.files("reasona.dashboard").joinpath("index.html").read_text(encoding="utf-8")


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
                    if mode == "make-plan":
                        data = collect_make_plan_state(workdir, plan_name)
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


def run_dashboard(
    workdir: str | Path, plan_name: str, plan_text: str, *,
    host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True, mode: str = "run-plan",
) -> None:
    """Serve until interrupted. `plan_text` is read once, at startup -- a
    plan's units/depends_on are fixed for the life of a run (only the
    ledger, re-read on every `/api/state` poll, actually changes), the
    same "read the plan once" assumption `run-plan` itself makes. Ignored
    entirely in `mode="make-plan"` (that mode has no PR units to parse).
    """
    workdir = Path(workdir)
    handler = _make_handler(workdir, plan_name, plan_text, mode=mode)
    server = ThreadingHTTPServer((host, port), handler)
    url = f"http://{host}:{server.server_port}/"
    print(f"reasona dashboard: {url}", flush=True)
    if open_browser:
        threading.Timer(0.3, webbrowser.open, args=(url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
