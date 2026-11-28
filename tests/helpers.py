"""A stdlib-only upstream server for the self-tests."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from http import server
from typing import Self


class _Handler(server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    mode = "normal"
    delay = 0.0

    def _handle(self):
        if self.mode == "fail":
            self.send_response(500)
            payload = b'{"mock":"fail"}'
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if self.delay:
            time.sleep(self.delay)
        payload = json.dumps(
            {"mock": self.mode, "method": self.command, "path": self.path}
        ).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("X-Mock", self.mode)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    do_GET = _handle
    do_POST = _handle

    def log_message(self, *args):
        pass


class MockServer:
    def __init__(self, mode: str = "normal", delay: float = 0.0) -> None:
        handler = type(
            f"Handler_{mode}_{id(self)}",
            (_Handler,),
            {"mode": mode, "delay": delay},
        )
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)


class _BackupHandler(server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    delay = 0.0
    fail_status = 0
    received: list[dict] | None = None
    block: threading.Event | None = None

    def _write(self, status: int, payload: dict) -> None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        read = 0
        while read < length:
            chunk = self.rfile.read(min(65536, length - read))
            if not chunk:
                break
            chunks.append(chunk)
            hasher.update(chunk)
            read += len(chunk)
        body = b"".join(chunks)
        if self.block is not None:
            self.block.wait(timeout=10)
        if self.delay:
            time.sleep(self.delay)
        record = {
            "path": self.path,
            "length_header": length,
            "received_bytes": read,
            "sha256": hasher.hexdigest(),
            "expected_sha256": self.headers.get("X-Expected-Sha256"),
            "content_length_header": self.headers.get("Content-Length"),
            "body": body,
        }
        if self.received is not None:
            self.received.append(record)
        if self.fail_status:
            self._write(self.fail_status, {"accepted": False, "status": self.fail_status})
            return
        self._write(
            201,
            {
                "accepted": read == length,
                "received_bytes": read,
                "sha256": hasher.hexdigest(),
            },
        )

    def do_GET(self):
        self._write(200, {"ready": True})

    def log_message(self, *args):
        pass


class BackupServer:
    """Backup-station mock with a record list, optional delay and failure mode."""

    def __init__(
        self,
        *,
        delay: float = 0.0,
        fail_status: int = 0,
        block: threading.Event | None = None,
    ) -> None:
        self.received: list[dict] = []
        handler = type(
            f"BackupHandler_{id(self)}",
            (_BackupHandler,),
            {
                "delay": delay,
                "fail_status": fail_status,
                "received": self.received,
                "block": block,
            },
        )
        self.httpd = server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )

    @property
    def url(self) -> str:
        host, port = self.httpd.server_address[:2]
        return f"http://{host}:{port}"

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *exc_info) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=5)
