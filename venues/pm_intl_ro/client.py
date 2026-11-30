"""Async read-only client for Gamma, CLOB books and Data API v2 trades.

Endpoints are from the review's Appendix A. Data API v1 returns HTTP 410; use v2.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}

log = logging.getLogger(__name__)


@dataclass
class RequestStats:
    requests: int = 0
    throttled_429: int = 0
    server_errors: int = 0
    transport_errors: int = 0
    retries: int = 0

    def summary(self, limiter: RateLimiter) -> str:
        return (
            f"requests {self.requests:,}, 429s {self.throttled_429}, 5xx/408 "
            f"{self.server_errors}, transport errors {self.transport_errors}, retries "
            f"{self.retries}; slow-downs {limiter.slowdowns}, lowest rate "
            f"{limiter.lowest_rate:.2f} req/s"
        )


@dataclass(frozen=True)
class HttpSettings:
    gamma_base: str
    clob_base: str
    data_api_base: str
    requests_per_second: float
    max_concurrency: int
    timeout_s: float
    max_retries: int
    user_agent: str

    @classmethod
    def from_config(cls, cfg: dict) -> HttpSettings:
        h = cfg["http"]
        return cls(**{k: h[k] for k in cls.__dataclass_fields__})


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


class IntlReadOnlyClient:
    def __init__(
        self, settings: HttpSettings, transport: httpx.AsyncBaseTransport | None = None
    ) -> None:
        self.s = settings
        self._limiter = RateLimiter(settings.requests_per_second)
        self._sem = asyncio.Semaphore(settings.max_concurrency)
        self._http = httpx.AsyncClient(
            timeout=settings.timeout_s,
            headers={"User-Agent": settings.user_agent, "Accept": "application/json"},
            transport=transport,
            follow_redirects=False,
        )
        self.stats = RequestStats()

    @property
    def requests_made(self) -> int:
        return self.stats.requests

    def stats_summary(self) -> str:
        return self.stats.summary(self._limiter)

    async def __aenter__(self) -> IntlReadOnlyClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._http.aclose()

    async def _request(self, method: str, url: str, **kw: Any) -> Any:
        last: Exception | None = None
        st = self.stats
        for attempt in range(self.s.max_retries + 1):
            if attempt:
                st.retries += 1
            async with self._sem:
                await self._limiter.acquire()
                st.requests += 1
                try:
                    r = await self._http.request(method, url, **kw)
                except httpx.TransportError as e:
                    st.transport_errors += 1
                    last = e
                else:
                    if r.status_code not in RETRY_STATUS:
                        r.raise_for_status()
                        self._limiter.on_success()
                        return r.json()
                    if r.status_code == 429:
                        st.throttled_429 += 1
                        self._limiter.on_throttled()
                    else:
                        st.server_errors += 1
                    last = httpx.HTTPStatusError(
                        f"HTTP {r.status_code}", request=r.request, response=r
                    )
                    retry_after = r.headers.get("Retry-After")
                    if retry_after and retry_after.isdigit():
                        await asyncio.sleep(float(retry_after))
                        continue
            # Exponential backoff with full jitter, outside the semaphore.
            await asyncio.sleep(random.uniform(0, min(30.0, 0.5 * 2**attempt)))
        assert last is not None
        raise last

    # ---- Gamma -------------------------------------------------------------------------

    async def get_event_by_slug(self, slug: str) -> dict | None:
        data = await self._request("GET", f"{self.s.gamma_base}/events", params={"slug": slug})
        if not data:
            return None
        if len(data) > 1:
            raise ValueError(f"slug {slug} matched {len(data)} events")
        return data[0]

    # ---- CLOB books (read-only) ----------------------------------------------------------

    async def get_book(self, token_id: str) -> dict:
        return await self._request("GET", f"{self.s.clob_base}/book", params={"token_id": token_id})

    async def get_books(self, token_ids: list[str]) -> list[dict]:
        """One POST /books call returns every book with the same server timestamp.

        POST here is a batched read, not an order. It carries no credentials.
        """
        body = [{"token_id": t} for t in token_ids]
        return await self._request("POST", f"{self.s.clob_base}/books", json=body)

    # ---- Data API v2 trades --------------------------------------------------------------

    async def iter_trade_pages(
        self, condition_id: str, *, taker_only: bool, page_size: int = 1000
    ) -> AsyncIterator[list[dict]]:
        params: dict[str, Any] = {"condition": condition_id, "limit": page_size}
        if not taker_only:
            params["taker_only"] = "false"
        cursor: str | None = None
        while True:
            q = dict(params, cursor=cursor) if cursor else params
            data = await self._request("GET", f"{self.s.data_api_base}/v2/trades", params=q)
            yield data.get("data", [])
            pg = data.get("pagination") or {}
            if not pg.get("has_more"):
                return
            cursor = pg.get("next_cursor")
            if not cursor:
                raise RuntimeError(f"has_more without next_cursor for {condition_id}")

    async def get_trades(self, condition_id: str, *, taker_only: bool) -> list[dict]:
        out: list[dict] = []
        async for page in self.iter_trade_pages(condition_id, taker_only=taker_only):
            out.extend(page)
        return out
