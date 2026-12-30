#!/usr/bin/env python3
"""
Zero-dependency local HTTP Sidecar server for Antigravity Token Monitor.

Security & Privacy guarantees:
- Binds strictly to 127.0.0.1 (loopback only).
- Makes zero outbound network requests.
- Serves strictly local static assets and read-only SQLite statistics.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Dict, Tuple
from urllib.parse import parse_qs, urlparse

from parser import TokenMonitorStore

STATIC_DIR = Path(__file__).resolve().parent / "static"

STATIC_ROUTES: Dict[str, Tuple[str, str]] = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "font-src 'self'; "
    "object-src 'none'; "
    "form-action 'none'; "
    "base-uri 'none'"
)


def make_handler(store: TokenMonitorStore) -> type[BaseHTTPRequestHandler]:
    class SidecarRequestHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: object) -> None:
            # Keep sidecar logs quiet for routine 30s polling; log errors only.
            return

        def log_error(self, format: str, *args: object) -> None:
            sys.stderr.write(f"[antigravity-token-monitor] {format % args}\n")
            sys.stderr.flush()

        def _send_bytes(
            self,
            status: int,
            body: bytes,
            content_type: str,
            cache_control: str = "no-store",
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Security-Policy", CSP_HEADER)
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _send_json(self, status: int, payload: object) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_bytes(status, body, "application/json; charset=utf-8", "no-store")

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            route = parsed.path

            if route in ("/health", "/healthz"):
                self._send_json(HTTPStatus.OK, {"status": "ok"})
                return

            if route == "/api/stats":
                qs = parse_qs(parsed.query)
                range_key = (qs.get("range") or ["today"])[0]
                sort_by = (qs.get("sort") or ["tokens"])[0]
                try:
                    data = store.get_stats(range_key=range_key, sort_by=sort_by)
                    self._send_json(HTTPStatus.OK, data)
                except Exception as exc:
                    self.log_error("Failed to compute stats: %s", exc)
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "本地统计读取失败"},
                    )
                return

            if route == "/api/requests":
                qs = parse_qs(parsed.query)
                range_key = (qs.get("range") or ["today"])[0]
                sort_by = (qs.get("sort") or ["time"])[0]
                conv_id = (qs.get("conv") or [""])[0]
                raw_limit = (qs.get("limit") or ["60"])[0]
                try:
                    limit = int(raw_limit)
                except ValueError:
                    limit = 60
                try:
                    data = store.get_requests(
                        range_key=range_key,
                        sort_by=sort_by,
                        conv_short_id=conv_id,
                        limit=limit,
                    )
                    self._send_json(HTTPStatus.OK, data)
                except Exception as exc:
                    self.log_error("Failed to load requests: %s", exc)
                    self._send_json(
                        HTTPStatus.INTERNAL_SERVER_ERROR,
                        {"error": "本地请求明细读取失败"},
                    )
                return

            if route in STATIC_ROUTES:
                filename, content_type = STATIC_ROUTES[route]
                file_path = STATIC_DIR / filename
                if not file_path.is_file():
                    self._send_json(HTTPStatus.NOT_FOUND, {"error": "asset not found"})
                    return
                try:
                    content = file_path.read_bytes()
                except OSError:
                    self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "read failed"})
                    return
                self._send_bytes(HTTPStatus.OK, content, content_type, "no-cache")
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    return SidecarRequestHandler


def parse_port() -> int:
    raw = os.environ.get("ANTIGRAVITY_SIDECAR_WEB_PORT", "").strip()
    if raw:
        try:
            port = int(raw)
            if 1 <= port <= 65535:
                return port
        except ValueError:
            pass
    return 18765


def main() -> int:
    port = parse_port()
    store = TokenMonitorStore()

    class ReusableThreadingServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = ReusableThreadingServer(("127.0.0.1", port), make_handler(store))

    def _shutdown_handler(signum: int, _frame: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _shutdown_handler)
            except (OSError, ValueError):
                pass

    sys.stdout.write(f"[antigravity-token-monitor] listening on http://127.0.0.1:{port}\n")
    sys.stdout.flush()

    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
