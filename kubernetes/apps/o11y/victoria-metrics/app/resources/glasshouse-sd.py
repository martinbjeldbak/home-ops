#!/usr/bin/env python3
"""HTTP service discovery for the LG TV in the glasshouse.

The TV powers its network stack down in standby, so a static scrape target
leaves vmagent with a permanently failing target. This exposes the target only
while the TV's exporter is reachable, and an empty target list otherwise.
"""

import json
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TV_METRICS_URL = os.environ.get(
    "TV_METRICS_URL", "http://lg-tv.internal:8080/api/prometheus/metrics"
)
TV_TARGET = os.environ.get("TV_TARGET", "lg-tv.internal:8080")
PROBE_INTERVAL = float(os.environ.get("PROBE_INTERVAL", "10"))
PROBE_TIMEOUT = float(os.environ.get("PROBE_TIMEOUT", "3"))
PORT = int(os.environ.get("PORT", "8080"))

_state = {"up": False, "probed": False}
_lock = threading.Lock()


def probe() -> None:
    last = None
    while True:
        try:
            with urllib.request.urlopen(TV_METRICS_URL, timeout=PROBE_TIMEOUT) as response:
                response.read(1)
            up = True
        except Exception:
            up = False

        with _lock:
            _state["up"] = up
            _state["probed"] = True

        if up != last:
            print(f"glasshouse tv reachable: {up}", flush=True)
            last = up

        time.sleep(PROBE_INTERVAL)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/healthz":
            self._reply(200, b"ok\n", "text/plain")
        elif self.path == "/targets":
            with _lock:
                up = _state["probed"] and _state["up"]
            body = json.dumps([{"targets": [TV_TARGET]}] if up else []).encode()
            self._reply(200, body, "application/json")
        else:
            self._reply(404, b"not found\n", "text/plain")

    def _reply(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args) -> None:
        pass


if __name__ == "__main__":
    threading.Thread(target=probe, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
