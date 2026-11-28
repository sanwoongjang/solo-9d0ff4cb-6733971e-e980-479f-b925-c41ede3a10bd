"""Self-tests for the reliable backup ingress (/app/backup).

Covers the whole contract: full buffering before forwarding, SHA-256 and
length verification, shared staging-quota accounting under concurrency, and
quota release on every failure path.  Real local HTTP backup stations are
used; nothing about the forwarding path is mocked.
"""

from __future__ import annotations

import hashlib
import socket
import threading
import time

import pytest

from gateway.app import create_app
from tests.helpers import BackupServer

QUOTA_BYTES = 4096
MAX_UPLOAD = 4096


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture()
def backup_server():
    with BackupServer() as server:
        yield server


@pytest.fixture()
def app(tmp_path, backup_server):
    application = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": str(tmp_path / "gateway.db"),
            "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
            "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
            "BACKUP_TARGET": backup_server.url,
            "BACKUP_TIMEOUT_SECONDS": 10.0,
            "STAGING_QUOTA_BYTES": QUOTA_BYTES,
            "BACKUP_MAX_UPLOAD_BYTES": MAX_UPLOAD,
            "ENFORCE_SINGLE_INSTANCE": False,
        }
    )
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def post_backup(client, data: bytes, sha: str | None, *, length=None):
    headers = {}
    if sha is not None:
        headers["X-Expected-Sha256"] = sha
    kwargs: dict = {"headers": headers, "data": data}
    if length is not None:
        # Bypass the test client's length management so a deliberately wrong
        # Content-Length reaches the route unchanged.
        kwargs["environ_overrides"] = {"CONTENT_LENGTH": str(length)}
    return client.post("/app/backup", **kwargs)


def raw_wsgi_post(app, data: bytes, *, content_length, sha256=None):
    """Call the WSGI app directly with an attacker-controlled CONTENT_LENGTH."""

    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/app/backup",
        "SERVER_NAME": "localhost",
        "SERVER_PORT": "80",
        "wsgi.url_scheme": "http",
        "wsgi.input": _BytesReader(data),
        "wsgi.errors": __import__("io").StringIO(),
        "wsgi.multithread": False,
        "wsgi.multiprocess": False,
        "wsgi.run_once": False,
    }
    if content_length is not None:
        environ["CONTENT_LENGTH"] = str(content_length)
    if sha256 is not None:
        environ["HTTP_X_EXPECTED_SHA256"] = sha256
    captured: dict = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = headers

    chunks = list(app(environ, start_response))
    captured["body"] = b"".join(chunks)
    return captured


# ------------------------------------------------------------------ happy path


def test_valid_upload_is_buffered_verified_and_forwarded(client, backup_server):
    payload = b"backup payload \x00\x01\x02 - " + bytes(range(256))
    response = post_backup(client, payload, sha256_hex(payload))
    assert response.status_code == 200, response.get_json()
    body = response.get_json()
    receipt = body["receipt"]
    assert receipt["forwarded"] is True
    assert receipt["size_bytes"] == len(payload)
    assert receipt["sha256"] == sha256_hex(payload)
    assert receipt["upstream"]["status"] == 201
    assert receipt["upstream"]["ok"] is True
    assert f'"sha256": "{sha256_hex(payload)}"' in receipt["upstream"]["body_preview"]
    # The station received exactly the raw bytes and an authoritative length.
    assert len(backup_server.received) == 1
    record = backup_server.received[0]
    assert record["path"] == "/backup"
    assert record["body"] == payload
    assert record["received_bytes"] == len(payload)
    assert record["content_length_header"] == str(len(payload))
    assert record["expected_sha256"] == sha256_hex(payload)
    # Reservation fully released once the response came back.
    assert body["quota"]["used_bytes"] == 0
    assert body["quota"]["available_bytes"] == QUOTA_BYTES


def test_backup_route_does_not_fall_through_to_business_proxy(client, backup_server):
    payload = b"x"
    response = post_backup(client, payload, sha256_hex(payload))
    assert response.status_code == 200
    assert "X-Gateway-Route" not in response.headers
    assert "receipt" in response.get_json()


# --------------------------------------------------------------- rejections


def test_sha256_mismatch_is_rejected_and_never_forwarded(client, backup_server):
    payload = b"important backup bytes"
    wrong = sha256_hex(b"different content")
    response = post_backup(client, payload, wrong)
    assert response.status_code == 422
    body = response.get_json()
    assert body["code"] == "sha256_mismatch"
    assert sha256_hex(payload) in body["error"]
    assert backup_server.received == []
    assert body["quota"]["used_bytes"] == 0


def test_missing_expected_sha256_is_rejected(client, backup_server):
    response = post_backup(client, b"abc", None)
    assert response.status_code == 400
    assert response.get_json()["code"] == "missing_sha256"
    assert backup_server.received == []


@pytest.mark.parametrize("bad_sha", ["abc", "z" * 64, "a" * 63, "A" * 65])
def test_malformed_sha256_is_rejected(client, backup_server, bad_sha):
    response = post_backup(client, b"abc", bad_sha)
    assert response.status_code == 400
    assert response.get_json()["code"] == "invalid_sha256"
    assert backup_server.received == []


def test_missing_content_length_is_rejected(client, backup_server):
    # A WSGI environ without CONTENT_LENGTH is exactly what a chunked upload
    # looks like to the application: the gateway cannot pre-reserve staging.
    captured = raw_wsgi_post(
        client.application,
        b"chunked-ish body",
        content_length=None,
        sha256=sha256_hex(b"chunked-ish body"),
    )
    assert captured["status"].startswith("411")
    import json as _json

    parsed = _json.loads(captured["body"])
    assert parsed["code"] == "length_required"
    assert backup_server.received == []


def test_truncated_body_is_rejected_and_not_forwarded(client, backup_server):
    payload = b"ten bytes!"  # 10 bytes
    assert len(payload) == 10
    # Declare 10 but only put 4 bytes on the WSGI input: the test client would
    # itself block on a short CONTENT_LENGTH, so drive the app directly.
    captured = raw_wsgi_post(
        client.application,
        payload[:4],
        content_length=10,
        sha256=sha256_hex(payload),
    )
    assert captured["status"].startswith("400")
    import json as _json

    parsed = _json.loads(captured["body"])
    assert parsed["code"] == "body_length_mismatch"
    assert "截断" in parsed["error"] or "长度不符" in parsed["error"]
    assert "实际收到 4" in parsed["error"]
    assert parsed["quota"]["used_bytes"] == 0
    assert backup_server.received == []


def test_exactly_declared_bytes_are_forwarded_with_pipelined_tail(client, backup_server):
    # The WSGI input holds more bytes than Content-Length declares.  HTTP
    # framing says the request body is exactly the declared 3 bytes; the tail
    # belongs to a later pipelined request and must not be consumed or block
    # the gateway on an idle keep-alive socket.
    prefix = b"abc"
    tail = b"def"
    captured = raw_wsgi_post(
        client.application,
        prefix + tail,
        content_length=3,
        sha256=sha256_hex(prefix),
    )
    assert captured["status"].startswith("200")
    import json as _json

    parsed = _json.loads(captured["body"])
    assert parsed["receipt"]["size_bytes"] == 3
    assert len(backup_server.received) == 1
    assert backup_server.received[0]["body"] == prefix
    assert backup_server.received[0]["received_bytes"] == 3


def test_upload_larger_than_single_file_limit_is_rejected(client, backup_server):
    payload = b"x" * (MAX_UPLOAD + 1)
    response = post_backup(client, payload, sha256_hex(payload))
    assert response.status_code == 413
    assert response.get_json()["code"] == "upload_too_large"
    assert backup_server.received == []


def test_get_on_backup_path_uses_proxy_not_the_ingress(client):
    # The ingress only binds POST; a GET falls through to the normal business
    # proxy (which here points at a dead upstream and answers 502), proving the
    # raw-body backup route never intercepts other methods.
    response = client.get("/app/backup")
    assert response.status_code == 502
    assert response.get_json()["error"] == "upstream_unreachable"


# ------------------------------------------------------------- quota rules


def test_oversize_request_rejected_before_reading_body(tmp_path):
    # Per-file cap is deliberately above the shared quota so the 507 comes from
    # the quota check rather than the upload-size guard.
    with BackupServer() as station:
        application = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": str(tmp_path / "oversize.db"),
                "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
                "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
                "BACKUP_TARGET": station.url,
                "BACKUP_TIMEOUT_SECONDS": 10.0,
                "STAGING_QUOTA_BYTES": 1000,
                "BACKUP_MAX_UPLOAD_BYTES": 10000,
                "ENFORCE_SINGLE_INSTANCE": False,
            }
        )
        client = application.test_client()
        quota = application.extensions["staging_quota"]
        payload = b"y" * (1000 + 10)
        response = post_backup(client, payload, sha256_hex(payload))
        assert response.status_code == 507
        body = response.get_json()
        assert body["code"] == "staging_quota_exceeded"
        assert body["quota"]["used_bytes"] == 0
        assert quota.used == 0
        assert station.received == []


def test_quota_contention_second_request_rejected_first_still_processes(
    app, tmp_path
):
    block = threading.Event()
    with BackupServer(block=block, delay=0.0) as station:
        application = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": str(tmp_path / "contention.db"),
                "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
                "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
                "BACKUP_TARGET": station.url,
                "BACKUP_TIMEOUT_SECONDS": 15.0,
                "STAGING_QUOTA_BYTES": 1000,
                "BACKUP_MAX_UPLOAD_BYTES": 1000,
                "ENFORCE_SINGLE_INSTANCE": False,
            }
        )
        quota = application.extensions["staging_quota"]
        first_payload = b"a" * 700
        second_payload = b"b" * 400  # 700 + 400 > 1000
        result: dict = {}

        def first_upload():
            client = application.test_client()
            result["response"] = post_backup(
                client, first_payload, sha256_hex(first_payload)
            )

        thread = threading.Thread(target=first_upload)
        thread.start()
        # Wait until the first upload's reservation is held inside forwarding.
        deadline = time.monotonic() + 5
        while quota.used == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
        assert quota.used == 700

        other = application.test_client()
        rejected = post_backup(other, second_payload, sha256_hex(second_payload))
        assert rejected.status_code == 507
        rejected_body = rejected.get_json()
        assert rejected_body["code"] == "staging_quota_exceeded"
        assert rejected_body["quota"]["used_bytes"] == 700
        assert rejected_body["quota"]["available_bytes"] == 300
        # The rejected upload never reached the station.
        assert len(station.received) == 0

        block.set()
        thread.join(timeout=10)
        assert not thread.is_alive()
        ok_response = result["response"]
        assert ok_response.status_code == 200
        assert ok_response.get_json()["receipt"]["upstream"]["status"] == 201
        # Reservation returned after the response completed.
        assert quota.used == 0
        assert len(station.received) == 1
        assert station.received[0]["body"] == first_payload


def test_two_concurrent_uploads_fit_and_both_release(tmp_path):
    with BackupServer(delay=0.3) as station:
        application = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": str(tmp_path / "fit.db"),
                "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
                "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
                "BACKUP_TARGET": station.url,
                "BACKUP_TIMEOUT_SECONDS": 15.0,
                "STAGING_QUOTA_BYTES": 1000,
                "BACKUP_MAX_UPLOAD_BYTES": 1000,
                "ENFORCE_SINGLE_INSTANCE": False,
            }
        )
        payload_a = b"a" * 400
        payload_b = b"b" * 600
        results: list = []
        errors: list = []

        def upload(data):
            try:
                client = application.test_client()
                results.append(post_backup(client, data, sha256_hex(data)))
            except Exception as exc:  # noqa: BLE001 - surface any thread failure
                errors.append(exc)

        threads = [
            threading.Thread(target=upload, args=(payload_a,)),
            threading.Thread(target=upload, args=(payload_b,)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        assert errors == []
        assert sorted(response.status_code for response in results) == [200, 200]
        assert application.extensions["staging_quota"].used == 0
        assert len(station.received) == 2


def test_quota_released_when_forwarding_fails(tmp_path):
    unreachable = f"http://127.0.0.1:{free_port()}"
    application = create_app(
        {
            "TESTING": True,
            "DATABASE_PATH": str(tmp_path / "fail.db"),
            "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
            "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
            "BACKUP_TARGET": unreachable,
            "BACKUP_TIMEOUT_SECONDS": 2.0,
            "STAGING_QUOTA_BYTES": 1000,
            "BACKUP_MAX_UPLOAD_BYTES": 1000,
            "ENFORCE_SINGLE_INSTANCE": False,
        }
    )
    quota = application.extensions["staging_quota"]
    payload = b"z" * 333
    response = post_backup(
        application.test_client(), payload, sha256_hex(payload)
    )
    # Verification passed, forwarding failed: no station, but quota returned.
    assert response.status_code == 200
    receipt = response.get_json()["receipt"]
    assert receipt["upstream"]["status"] is None
    assert receipt["upstream"]["ok"] is False
    assert receipt["upstream"]["error"]
    assert quota.used == 0


def test_backup_station_error_status_is_relayed_in_receipt(tmp_path):
    with BackupServer(fail_status=503) as station:
        application = create_app(
            {
                "TESTING": True,
                "DATABASE_PATH": str(tmp_path / "err.db"),
                "DEFAULT_MANAGEMENT_TARGET": "http://127.0.0.1:9",
                "DEFAULT_BUSINESS_TARGET": "http://127.0.0.1:9",
                "BACKUP_TARGET": station.url,
                "BACKUP_TIMEOUT_SECONDS": 10.0,
                "STAGING_QUOTA_BYTES": 1000,
                "BACKUP_MAX_UPLOAD_BYTES": 1000,
                "ENFORCE_SINGLE_INSTANCE": False,
            }
        )
        payload = b"err-test"
        response = post_backup(
            application.test_client(), payload, sha256_hex(payload)
        )
        assert response.status_code == 200
        upstream = response.get_json()["receipt"]["upstream"]
        assert upstream["status"] == 503
        assert upstream["ok"] is False
        assert application.extensions["staging_quota"].used == 0
        assert len(station.received) == 1


# ------------------------------------------------------------- status surface


def test_status_exposes_backup_target_and_quota(client):
    body = client.get("/api/status").get_json()
    assert body["backup"]["target"].startswith("http://127.0.0.1:")
    assert body["backup"]["max_upload_bytes"] == MAX_UPLOAD
    assert body["staging_quota"] == {
        "limit_bytes": QUOTA_BYTES,
        "used_bytes": 0,
        "available_bytes": QUOTA_BYTES,
    }


class _BytesReader:
    """Minimal wsgi.input that returns exactly the wrapped bytes."""

    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def read(self, size=-1):
        if size is None or size < 0:
            chunk = self._data[self._pos:]
            self._pos = len(self._data)
            return chunk
        chunk = self._data[self._pos:self._pos + size]
        self._pos += len(chunk)
        return chunk

    def readline(self):  # pragma: no cover - not used by the route
        return b""

    def readlines(self, hint=None):  # pragma: no cover
        return []

    def __iter__(self):  # pragma: no cover
        return iter(self._data.splitlines(keepends=True))
