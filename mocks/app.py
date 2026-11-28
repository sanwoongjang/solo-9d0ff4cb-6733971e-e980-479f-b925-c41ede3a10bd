"""Tiny preset upstream used by docker compose and the self-tests.

Role is chosen by container hostname (mock-normal / mock-slow /
mock-unreachable / mock-backup) or by the MOCK_MODE environment variable.

The ``mock-backup`` role emulates the legacy backup station: it starts
spooling the request body to disk as soon as the first bytes arrive and only
returns its receipt after the whole body was written, optionally after a
configurable delay so the gateway's held-during-forwarding quota can be
observed.
"""

from __future__ import annotations

import hashlib
import json
import os
import socket
import sys
import tempfile
import time
from http import server

MODE = os.environ.get("MOCK_MODE") or socket.gethostname().split(".")[0]


class Handler(server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self, status: int, payload: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Mock-Mode", MODE)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _handle_backup(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        expected = (self.headers.get("X-Expected-Sha256") or "").strip().lower()
        delay = float(os.environ.get("MOCK_BACKUP_DELAY_SECONDS", "0"))
        store_dir = os.environ.get("MOCK_BACKUP_STORE", "/tmp/mock-backup")
        os.makedirs(store_dir, exist_ok=True)

        hasher = hashlib.sha256()
        written = 0
        # Open (and therefore start writing) before reading the whole body:
        # this mirrors the old station that persists bytes as they arrive.
        fd, spool_path = tempfile.mkstemp(prefix="upload-", dir=store_dir)
        try:
            with os.fdopen(fd, "wb") as spool:
                while written < length:
                    chunk = self.rfile.read(min(65536, length - written))
                    if not chunk:
                        break
                    spool.write(chunk)
                    spool.flush()
                    hasher.update(chunk)
                    written += len(chunk)
            if written != length:
                # Simulate what the legacy station would leave behind: a
                # truncated file and an error receipt.
                payload = json.dumps(
                    {
                        "backup": MODE,
                        "accepted": False,
                        "reason": "client closed early; partial file kept",
                        "stored_path": spool_path,
                        "received_bytes": written,
                        "declared_bytes": length,
                    },
                    ensure_ascii=False,
                ).encode()
                self._respond(400, payload, "application/json")
                return
            # The station deliberately holds the connection open before
            # answering so the gateway keeps reserving staging bytes.
            if delay:
                time.sleep(delay)
            actual = hasher.hexdigest()
            digest_ok = bool(expected) and actual == expected
            payload = json.dumps(
                {
                    "backup": MODE,
                    "accepted": digest_ok,
                    "stored_path": spool_path,
                    "received_bytes": written,
                    "sha256": actual,
                    "expected_sha256": expected or None,
                    "delay_seconds": delay,
                    "ts": time.time(),
                },
                ensure_ascii=False,
            ).encode()
            self._respond(201 if digest_ok else 422, payload, "application/json")
        except OSError as exc:
            payload = json.dumps(
                {"backup": MODE, "accepted": False, "error": str(exc)}
            ).encode()
            self._respond(500, payload, "application/json")

    def _handle(self) -> None:
        if MODE == "mock-backup":
            if self.command == "POST":
                self._handle_backup()
                return
            payload = json.dumps(
                {"backup": MODE, "ready": True, "path": self.path}
            ).encode()
            self._respond(200, payload, "application/json")
            return

        body = b""
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            body = self.rfile.read(length)
        if MODE == "mock-unreachable":
            # Name resolves, nothing listens on that port.
            self._respond(502, b'{"mock":"unreachable"}', "application/json")
            return
        if MODE == "mock-slow":
            time.sleep(float(os.environ.get("MOCK_SLOW_SECONDS", "5")))
        payload = json.dumps(
            {
                "mock": MODE,
                "method": self.command,
                "path": self.path,
                "body": body.decode("utf-8", errors="replace"),
                "ts": time.time(),
            },
            ensure_ascii=False,
        ).encode()
        self._respond(200, payload, "application/json")

    do_GET = _handle
    do_POST = _handle
    do_PUT = _handle
    do_PATCH = _handle
    do_DELETE = _handle
    do_HEAD = _handle

    def log_message(self, fmt, *args):  # quieter compose logs
        sys.stderr.write(f"{MODE} - {fmt % args}\n")


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    server.ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()
