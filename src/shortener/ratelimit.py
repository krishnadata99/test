"""In-process token-bucket rate limiter.

Chosen over a fixed window because a fixed window lets a client burst 2x the
quota across a boundary. The bucket is lazily refilled on read, so there is no
background timer to supervise.

Scope: single process. A multi-replica deployment needs a shared store (Redis
``INCR`` with expiry, or a sliding-window script); the interface here is
deliberately small enough to swap. Recorded as a known limitation.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass


@dataclass
class _Bucket:
    tokens: float
    last_refill: float


class TokenBucketRateLimiter:
    def __init__(
        self,
        *,
        capacity: int,
        refill_per_second: float,
        clock=time.monotonic,
        max_tracked_identities: int = 10_000,
    ) -> None:
        if capacity < 1:
            raise ValueError("capacity must be >= 1")
        if refill_per_second <= 0:
            raise ValueError("refill_per_second must be > 0")
        self._capacity = float(capacity)
        self._refill = float(refill_per_second)
        self._clock = clock
        self._max_tracked = max_tracked_identities
        self._buckets: dict[str, _Bucket] = {}
        self._lock = threading.Lock()

    def check(self, identity: str, cost: float = 1.0) -> tuple[bool, float]:
        """Consume ``cost`` tokens for ``identity``.

        Returns ``(allowed, retry_after_seconds)``. ``retry_after`` is 0 when
        allowed.
        """
        now = self._clock()
        with self._lock:
            bucket = self._buckets.get(identity)
            if bucket is None:
                self._evict_if_needed(now)
                bucket = _Bucket(tokens=self._capacity, last_refill=now)
                self._buckets[identity] = bucket

            elapsed = max(0.0, now - bucket.last_refill)
            bucket.tokens = min(self._capacity, bucket.tokens + elapsed * self._refill)
            bucket.last_refill = now

            if bucket.tokens >= cost:
                bucket.tokens -= cost
                return True, 0.0

            deficit = cost - bucket.tokens
            return False, deficit / self._refill

    def _evict_if_needed(self, now: float) -> None:
        """Bound memory: an unbounded identity map is a trivial DoS vector.

        Evicts the least recently touched entries once the cap is hit.
        """
        if len(self._buckets) < self._max_tracked:
            return
        victims = sorted(self._buckets.items(), key=lambda item: item[1].last_refill)
        for identity, _ in victims[: max(1, self._max_tracked // 10)]:
            self._buckets.pop(identity, None)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()
