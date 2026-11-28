"""Process-wide staging byte budget shared by concurrent backup uploads.

Every accepted upload reserves its exact declared body size before any byte is
read.  The reservation stays held while the body is being received *and* while
it is being forwarded to the backup site; it is returned when the response has
been fully relayed, or as soon as the upload or the forwarding fails.

Requests that do not fit the remaining budget are rejected before the gateway
buffers anything, so a slow large upload can never exhaust memory at the
expense of the uploads already accepted.
"""

from __future__ import annotations

import threading


class QuotaExceededError(Exception):
    """Raised when a request cannot reserve its declared staging bytes."""

    def __init__(self, *, requested: int, limit: int, used: int) -> None:
        self.requested = requested
        self.limit = limit
        self.used = used
        self.available = max(0, limit - used)
        super().__init__(
            f"暂存额度不足：本次需要 {requested} 字节，"
            f"总额度 {limit} 字节，已占用 {used} 字节，剩余 {self.available} 字节"
        )


class StagingQuota:
    def __init__(self, limit_bytes: int) -> None:
        self._limit = int(limit_bytes)
        self._used = 0
        self._lock = threading.Lock()

    @property
    def limit(self) -> int:
        return self._limit

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    @property
    def available(self) -> int:
        with self._lock:
            return max(0, self._limit - self._used)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {
                "limit_bytes": self._limit,
                "used_bytes": self._used,
                "available_bytes": max(0, self._limit - self._used),
            }

    def reserve(self, size: int) -> int:
        """Reserve ``size`` bytes or raise :class:`QuotaExceededError`.

        Returns the new total of reserved bytes.  A reservation of zero bytes
        is accepted but still goes through the same accounting path.
        """

        size = int(size)
        if size < 0:
            raise ValueError("reservation size must not be negative")
        with self._lock:
            if self._used + size > self._limit:
                raise QuotaExceededError(
                    requested=size, limit=self._limit, used=self._used
                )
            self._used += size
            return self._used

    def release(self, size: int) -> int:
        """Return a previous reservation; never raises on over-release."""

        size = int(size)
        if size <= 0:
            with self._lock:
                return self._used
        with self._lock:
            self._used = max(0, self._used - size)
            return self._used
