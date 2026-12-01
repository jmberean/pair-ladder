"""Polymarket US retail REST client (v1 endpoints, as used by the official SDK 2.4.1).

Retry policy (plan 7.7): GETs and cancels are idempotent and retried with backoff. Order
creates and modifies are sent once; a timeout or transport error raises
OrderStateUnknown, and the caller must reconcile open orders before acting again.

Every create and modify goes through a pre-trade guard (risk/guard.py); the client will
not send one without it.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from venues.pm_us.auth import Signer
from venues.ratelimit import RateLimiter

log = logging.getLogger(__name__)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str, path: str) -> None:
        super().__init__(f"HTTP {status} on {path}: {body[:500]}")
        self.status, self.body, self.path = status, body, path


class OrderStateUnknown(RuntimeError):
    """A create or modify may or may not have reached the venue. Reconcile first."""


@dataclass(frozen=True)
class UsSettings:
    api_base: str
    gateway_base: str
    ws_base: str
    requests_per_second: float
    max_concurrency: int
    timeout_s: float
    max_retries: int
    user_agent: str

    @classmethod
    def from_config(cls, cfg: dict) -> UsSettings:
        u = cfg["us"]
        return cls(**{k: u[k] for k in cls.__dataclass_fields__})


@dataclass
class CallLog:
    """Latency per endpoint, for E4 and for spotting slow calls."""
    # (method, path, status, ms)
    calls: list[tuple[str, str, int, float]] = field(default_factory=list)
    throttled: int = 0

    def add(self, method: str, path: str, status: int, ms: float) -> None:
        self.calls.append((method, path, status, ms))


def amount(px: float | str) -> dict[str, str]:
    return {"value": f"{float(px):.2f}", "currency": "USD"}


class UsClient:
    def __init__(self, settings: UsSettings, signer: Signer | None = None,
                 guard_check: Callable[[dict], None] | None = None,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.s = settings
        self.signer = signer
        self.guard_check = guard_check
        self._limiter = RateLimiter(settings.requests_per_second)
        self._sem = asyncio.Semaphore(settings.max_concurrency)
        self._http = httpx.AsyncClient(
            timeout=settings.timeout_s, transport=transport, follow_redirects=False,
            headers={"User-Agent": settings.user_agent, "Accept": "application/json"})
        self.log = CallLog()

    async def __aenter__(self) -> UsClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._http.aclose()

    # ---- transport ----------------------------------------------------------------------

    async def _once(self, method: str, base: str, path: str, *, keyed: bool,
                    params: list[tuple[str, str]] | None, body: dict | None) -> httpx.Response:
        headers = {}
        if keyed:
            if self.signer is None:
                raise RuntimeError("this call needs credentials (no signer)")
            headers = self.signer.headers(method, path)
        async with self._sem:
            await self._limiter.acquire()
            t0 = time.perf_counter()
            r = await self._http.request(method, base + path, params=params, json=body,
                                         headers=headers)
            self.log.add(method, path, r.status_code, (time.perf_counter() - t0) * 1000)
        if r.status_code == 429:
            self.log.throttled += 1
            self._limiter.on_throttled()
        elif r.status_code < 400:
            self._limiter.on_success()
        return r

    async def _call(self, method: str, path: str, *, keyed: bool = True, public: bool = False,
                    params: list[tuple[str, str]] | None = None, body: dict | None = None,
                    retry: bool = True) -> Any:
        base = self.s.gateway_base if public else self.s.api_base
        attempts = self.s.max_retries + 1 if retry else 1
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                r = await self._once(method, base, path, keyed=keyed, params=params, body=body)
            except httpx.TransportError as e:
                if not retry:
                    raise OrderStateUnknown(f"{method} {path}: {e!r}") from e
                last = e
            else:
                if r.status_code < 400:
                    return r.json() if r.content else None
                if r.status_code not in RETRY_STATUS or not retry:
                    if not retry and r.status_code in (408, 502, 503, 504):
                        raise OrderStateUnknown(f"{method} {path}: HTTP {r.status_code}")
                    raise ApiError(r.status_code, r.text, path)
                last = ApiError(r.status_code, r.text, path)
            if attempt + 1 < attempts:
                await asyncio.sleep(max(1.0 if isinstance(last, ApiError) and last.status == 429
                                        else 0.0, random.uniform(0, 0.25 * 2**attempt)))
        assert last is not None
        raise last

    # ---- public market data (gateway, no key) -------------------------------------------

    async def markets(self, **params: Any) -> list[dict]:
        out, offset, limit = [], 0, int(params.pop("limit", 200))
        while True:
            q = _query({**params, "limit": limit, "offset": offset})
            page = (await self._call("GET", "/v1/markets", public=True, keyed=False,
                                     params=q)).get("markets", [])
            out += page
            if len(page) < limit:
                return out
            offset += limit

    async def market(self, slug: str) -> dict:
        r = await self._call("GET", f"/v1/market/slug/{slug}", public=True, keyed=False)
        return r.get("market", r)

    async def book(self, slug: str) -> dict:
        r = await self._call("GET", f"/v1/markets/{slug}/book", public=True, keyed=False)
        return r.get("marketData", r)

    # ---- account (keyed, read) ----------------------------------------------------------

    async def balances(self) -> list[dict]:
        return (await self._call("GET", "/v1/account/balances")).get("balances", [])

    async def positions(self, slug: str | None = None) -> dict[str, dict]:
        out: dict[str, dict] = {}
        cursor = None
        while True:
            q = _query({"market": slug, "limit": 100, "cursor": cursor})
            r = await self._call("GET", "/v1/portfolio/positions", params=q)
            out.update(r.get("positions") or {})
            cursor = r.get("nextCursor")
            if r.get("eof", True) or not cursor:
                return out

    async def activities(self, slug: str | None = None, limit: int = 100) -> list[dict]:
        q = _query({"marketSlug": slug, "limit": limit})
        return (await self._call("GET", "/v1/portfolio/activities", params=q)
                ).get("activities", [])

    async def open_orders(self, slugs: list[str] | None = None) -> list[dict]:
        q = _query({"slugs": slugs or None})
        return (await self._call("GET", "/v1/orders/open", params=q)).get("orders", [])

    async def order(self, order_id: str) -> dict:
        return (await self._call("GET", f"/v1/order/{order_id}")).get("order", {})

    async def preview(self, req: dict) -> dict:
        """Price an order without placing it."""
        return await self._call("POST", "/v1/order/preview", body={"request": req})

    # ---- orders (keyed, write) ----------------------------------------------------------

    def _check(self, req: dict) -> None:
        if self.guard_check is None:
            raise RuntimeError("no pre-trade guard configured; refusing to send an order")
        self.guard_check(req)

    async def create(self, req: dict) -> dict:
        self._check(req)
        return await self._call("POST", "/v1/orders", body=req, retry=False)

    async def modify(self, order_id: str, req: dict, intent: str) -> None:
        """Cancel-replace. v1 modify has no intent field; the guard needs it."""
        self._check({**req, "intent": intent})
        await self._call("POST", f"/v1/order/{order_id}/modify", body=req, retry=False)

    async def cancel(self, order_id: str, slug: str) -> None:
        await self._call("POST", f"/v1/order/{order_id}/cancel", body={"marketSlug": slug})

    async def cancel_all(self, slugs: list[str] | None = None) -> list[str]:
        r = await self._call("POST", "/v1/orders/open/cancel", body={"slugs": slugs or []})
        return (r or {}).get("canceledOrderIds", [])


def _query(params: dict[str, Any]) -> list[tuple[str, str]]:
    """Query pairs as the SDK builds them: lists repeat the key, booleans are lowercase."""
    out: list[tuple[str, str]] = []
    for k, v in params.items():
        if v is None:
            continue
        for item in v if isinstance(v, list) else [v]:
            out.append((k, str(item).lower() if isinstance(item, bool) else str(item)))
    return out
