"""Token bucket with adaptive slow-down, shared by every venue client."""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)


class RateLimiter:
    """Token bucket shared by all requests of one client, with adaptive slow-down.

    On throttling (429) the rate halves, down to min_rate. After `recover_after`
    consecutive successes it grows by 10%, back up to the configured ceiling.
    """

    def __init__(self, rate: float, burst: float | None = None, *, min_rate: float = 0.5,
                 recover_after: int = 50) -> None:
        self.ceiling = rate
        self.rate = rate
        self.min_rate = min_rate
        self.recover_after = recover_after
        self.capacity = burst if burst is not None else max(1.0, rate)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self._lock = asyncio.Lock()
        self._ok_streak = 0
        self.slowdowns = 0
        self.lowest_rate = rate

    def on_throttled(self) -> None:
        self._ok_streak = 0
        new = max(self.min_rate, self.rate / 2)
        if new < self.rate:
            self.rate = new
            self.slowdowns += 1
            self.lowest_rate = min(self.lowest_rate, new)
            log.warning("throttled: rate lowered to %.2f req/s", new)
        self.tokens = min(self.tokens, 0.0)

    def on_success(self) -> None:
        self._ok_streak += 1
        if self.rate < self.ceiling and self._ok_streak >= self.recover_after:
            self._ok_streak = 0
            self.rate = min(self.ceiling, self.rate * 1.1)

    async def acquire(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
                self.updated = now
                if self.tokens >= 1.0:
                    self.tokens -= 1.0
                    return
                await asyncio.sleep((1.0 - self.tokens) / self.rate)
