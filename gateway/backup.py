"""Reliable backup upload: buffer fully, verify SHA-256, then forward once.

The legacy backup station starts writing as soon as the request body starts
arriving, so a truncated upload leaves a corrupt partial file behind.  This
module makes the gateway the trust boundary:

1. The request must carry a single ``Content-Length`` and an expected
   SHA-256 digest (``X-Expected-Sha256``).  Chunked uploads without a length
   are refused because the gateway cannot know the staging cost upfront.
2. The declared length is reserved against the shared staging quota *before*
   any body byte is read.  Insufficient quota means an immediate rejection.
3. The whole body is read into memory and the actual byte count must match
   ``Content-Length`` exactly; a truncated (short) body is rejected.  Bytes
   past the declared length belong to a later pipelined request and are never
   consumed here, so an idle keep-alive socket cannot block the upload.
4. The SHA-256 of the received bytes must equal the expected digest,
   otherwise the package is rejected and never forwarded.
5. Only after both checks pass is one request sent to the backup station,
   carrying the same ``Content-Length`` and the raw, unmodified bytes.
6. The staging reservation is held for the whole forwarding phase and
   released once the upstream answer is relayed or any step fails.
"""

from __future__ import annotations

import hashlib
import logging
import re

from werkzeug.exceptions import ClientDisconnected

from .forwarding import HOP_BY_HOP_HEADERS, build_upstream_url, request_upstream
from .staging import QuotaExceededError, StagingQuota

logger = logging.getLogger(__name__)

# Read the request body in bounded chunks even though its total size has
# already passed the quota check.
READ_CHUNK_SIZE = 64 * 1024

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")

# Request headers that describe this particular hop or were consumed by the
# gateway and must not be blindly replayed upstream.
_BACKUP_STRIPPED_HEADERS = HOP_BY_HOP_HEADERS | {
    "host",
    "content-length",
    "x-expected-sha256",
    "accept-encoding",
}


class BackupError(Exception):
    """A rejection that maps to a specific HTTP status for the operator."""

    def __init__(self, message: str, *, status: int, code: str) -> None:
        super().__init__(message)
        self.message = message
        self.http_status = status
        self.code = code


def normalize_expected_sha256(raw: object) -> str:
    if not isinstance(raw, str):
        raise BackupError(
            "缺少 X-Expected-Sha256 请求头：必须提供预期的 SHA-256 摘要",
            status=400,
            code="missing_sha256",
        )
    value = raw.strip().lower()
    if not _SHA256_RE.match(value):
        raise BackupError(
            "X-Expected-Sha256 必须是 64 位十六进制 SHA-256 摘要",
            status=400,
            code="invalid_sha256",
        )
    return value


def parse_content_length(headers) -> int:
    """Return the unique, non-negative Content-Length or raise BackupError."""

    raw = headers.get("Content-Length")
    if raw is None:
        raise BackupError(
            "必须携带 Content-Length：网关按声明长度预留暂存额度，"
            "不接受 Transfer-Encoding: chunked 的上传",
            status=411,
            code="length_required",
        )
    # getlist collapses repeated headers; a duplicated length is ambiguous.
    values = [value.strip() for value in headers.getlist("Content-Length") if value.strip()]
    if len(values) != 1 or not values[0].isdigit():
        raise BackupError(
            "Content-Length 必须是唯一的非负整数",
            status=400,
            code="invalid_content_length",
        )
    return int(values[0])


class BackupService:
    def __init__(
        self,
        target: str,
        quota: StagingQuota,
        *,
        forward_timeout_seconds: float,
        max_upload_bytes: int | None = None,
    ) -> None:
        self.target = target
        self.quota = quota
        self.forward_timeout_seconds = float(forward_timeout_seconds)
        self.max_upload_bytes = max_upload_bytes

    # ---------------------------------------------------------------- public

    def handle_upload(self, request) -> dict:
        """Run the full buffer-verify-forward pipeline for one request."""

        expected_sha = normalize_expected_sha256(request.headers.get("X-Expected-Sha256"))
        declared_length = parse_content_length(request.headers)
        if self.max_upload_bytes is not None and declared_length > self.max_upload_bytes:
            raise BackupError(
                f"声明大小 {declared_length} 字节超过单次上传上限 "
                f"{self.max_upload_bytes} 字节",
                status=413,
                code="upload_too_large",
            )

        # Reserve before reading: an over-budget upload is turned away without
        # spending memory or reading any of its body.
        try:
            self.quota.reserve(declared_length)
        except QuotaExceededError as exc:
            raise BackupError(
                str(exc), status=507, code="staging_quota_exceeded"
            ) from exc

        reserved = declared_length
        try:
            try:
                body, actual_length, digest_hex = self._read_and_hash(
                    request, declared_length
                )
            except ClientDisconnected:
                # Werkzeug raises this when the WSGI input ends before the
                # declared Content-Length: a truncated upload.
                raise BackupError(
                    "请求体被截断：连接在收齐 Content-Length 声明的 "
                    f"{declared_length} 字节前结束，包已拒收且不会转发",
                    status=400,
                    code="body_truncated",
                ) from None
            if actual_length != declared_length:
                raise BackupError(
                    "请求体被截断或长度不符：Content-Length 声明 "
                    f"{declared_length} 字节，实际收到 {actual_length} 字节，"
                    "包已拒收且不会转发",
                    status=400,
                    code="body_length_mismatch",
                )
            if digest_hex != expected_sha:
                raise BackupError(
                    "SHA-256 校验失败：实际收到内容的摘要为 "
                    f"{digest_hex}，与预期 {expected_sha} 不符，包已拒收且不会转发",
                    status=422,
                    code="sha256_mismatch",
                )
            receipt = self._forward(request, body, declared_length, digest_hex)
            return receipt
        finally:
            # Held during forwarding as well; returned on success, upload
            # failure and forwarding failure alike.
            self.quota.release(reserved)

    # --------------------------------------------------------------- helpers

    def _read_and_hash(self, request, declared_length: int) -> tuple[bytes, int, str]:
        hasher = hashlib.sha256()
        chunks: list[bytes] = []
        received = 0
        # Read from the raw WSGI input, not request.stream: Werkzeug wraps the
        # latter in a LimitedStream capped at Content-Length, which turns a
        # short read into a ClientDisconnected instead of letting us report a
        # clean truncation rejection.
        stream = request.environ["wsgi.input"]
        while received < declared_length:
            chunk = stream.read(min(READ_CHUNK_SIZE, declared_length - received))
            if not chunk:
                # EOF before the declared number of bytes: a truncated upload.
                break
            chunks.append(chunk)
            hasher.update(chunk)
            received += len(chunk)
        # Per HTTP framing the request body is exactly Content-Length bytes;
        # any further bytes on the socket belong to a subsequent (pipelined)
        # request and must not be read here with a blocking read, which would
        # hang on an idle keep-alive connection.  A short read above is what
        # surfaces truncation, and a digest mismatch catches tampered prefixes.
        return b"".join(chunks), received, hasher.hexdigest()

    def _forward(
        self, request, body: bytes, length: int, digest_hex: str
    ) -> dict:
        url = build_upstream_url(self.target, "backup")
        headers = self._forward_headers(request, length, digest_hex)
        upstream = request_upstream(
            url,
            method="POST",
            headers=headers,
            body=body,
            timeout=self.forward_timeout_seconds,
        )
        return {
            "forwarded": True,
            "target": self.target,
            "url": url,
            "size_bytes": length,
            "sha256": digest_hex,
            "upstream": {
                "status": upstream.status,
                "ok": upstream.ok,
                "latency_ms": round(upstream.latency_ms, 1),
                "error": upstream.error,
                "content_type": upstream.header("Content-Type"),
                "body_preview": upstream.body_text(limit=4000),
            },
        }

    @staticmethod
    def _forward_headers(request, length: int, digest_hex: str) -> dict[str, str]:
        forwarded: dict[str, str] = {}
        for key, value in request.headers.items():
            if key.lower() in _BACKUP_STRIPPED_HEADERS:
                continue
            forwarded[key] = value
        # Explicit, authoritative length for the raw bytes we send.
        forwarded["Content-Type"] = request.headers.get("Content-Type", "application/octet-stream")
        forwarded["Content-Length"] = str(length)
        forwarded["X-Expected-Sha256"] = digest_hex
        return forwarded
