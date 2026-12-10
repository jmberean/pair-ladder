"""Polymarket US retail REST client (v1 endpoints, as used by the official SDK 2.4.1).

Retry policy (plan 7.7): GETs and cancels are idempotent and retried with backoff (408, 425,
429, 5xx and timeouts). Order creates and modifies are sent once; a transport error or an HTTP
408, 500, 502, 503 or 504 raises OrderStateUnknown, because the order may already have been
placed (audit B4). The caller must reconcile open orders before acting again. Any other
4xx is a definite refusal and raises ApiError. On a create or modify only a 2xx is a success:
a 1xx or 3xx raises OrderStateUnknown, and so does a create answered 2xx with no body (its order
id is unknown, audit W6-7).

Every create and modify goes through a pre-trade guard (risk/guard.py); the client will
not send one without it. Each create and modify carries a fresh Idempotency-Key header
(uuid4), made once per logical call, as the docs ask. The key is never logged or recorded.
"""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import random
import time
import uuid
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx

from venues.pm_us.auth import Signer
from venues.pm_us.sanitize import Scrubber, redact
from venues.ratelimit import RateLimiter

# Wire time (ms) of the last HTTP request made in the current task: from just after the rate
# limiter released it to the response. A caller that times a whole call (limiter wait
# included) reads this after the await to split venue latency from our own queueing (kill
# switch 7 must judge the venue only; Dec 7 live: 253 ms p95 timed, ~68 ms on the wire).
# Directly awaited coroutines share the task's context, so concurrent tasks never mix.
WIRE_MS: ContextVar[float | None] = ContextVar("pm_us_wire_ms", default=None)

log = logging.getLogger(__name__)

# websockets logs the signed handshake headers at DEBUG (audit W6-13): keep it at WARNING, and
# any child logger that already exists with it.
for _name in ("websockets", *(n for n in logging.root.manager.loggerDict
                              if n.startswith("websockets."))):
    logging.getLogger(_name).setLevel(logging.WARNING)

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
# Statuses on a create or modify that may or may not have placed the order (reconcile first).
# A 500 is included: the venue can fail after it has placed the order (audit B4).
UNKNOWN_STATUS = {408, 500, 502, 503, 504}
DEFAULT_CANCEL_RESERVE = 0.4  # plan 7.7: share of the bucket kept for cancels


class ApiError(RuntimeError):
    def __init__(self, status: int, body: str, path: str) -> None:
        super().__init__(f"HTTP {status} on {path}: {body[:500]}")
        self.status, self.body, self.path = status, body, path


class SendAborted(RuntimeError):
    """A write refused on our side after its waits, before anything reached the wire (the kill
    file appeared while it queued). Safe: nothing was sent."""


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
    # Share of requests_per_second kept for cancels (config key [us] cancel_reserve).
    cancel_reserve: float = DEFAULT_CANCEL_RESERVE

    def __post_init__(self) -> None:
        if not 0.0 <= self.cancel_reserve < 1.0:
            raise ValueError(f"cancel_reserve must be in [0, 1), got {self.cancel_reserve}")

    @classmethod
    def from_config(cls, cfg: dict) -> UsSettings:
        """Required keys raise KeyError as before; optional ones fall back to their default."""
        u = cfg["us"]
        kwargs = {}
        for f in dataclasses.fields(cls):
            if f.default is dataclasses.MISSING:
                kwargs[f.name] = u[f.name]
            else:
                kwargs[f.name] = u.get(f.name, f.default)
        return cls(**kwargs)


class CancelLaneLimiter(RateLimiter):
    """Token bucket with a reserved cancel lane (plan 7.7, kill switch 8).

    The bucket holds `capacity` tokens and refills at `rate`. The top `reserve` share of the
    capacity is kept for cancels: a cancel takes a token whenever one is left, while every
    other request takes one only while more than the reserve remains. A burst of requotes
    therefore cannot starve a cancel. The 429 slow-down of RateLimiter is unchanged.

    There is no lock held across a wait: a non-cancel waiting for tokens does not hold up a
    cancel that arrives later.
    """

    def __init__(self, rate: float, reserve: float = DEFAULT_CANCEL_RESERVE,
                 burst: float | None = None, *, clock: Callable[[], float] = time.monotonic,
                 **kw: Any) -> None:
        if not 0.0 <= reserve < 1.0:
            raise ValueError(f"cancel reserve must be in [0, 1), got {reserve}")
        super().__init__(rate, burst, **kw)
        self._clock = clock
        self.updated = clock()
        self.reserve = reserve
        self.reserve_tokens = reserve * self.capacity
        self.deferred = 0   # non-cancel requests that had to wait for the reserve
        self.cancels = 0    # cancel requests admitted

    def _refill(self) -> None:
        now = self._clock()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def on_throttled(self) -> None:
        self._refill()  # settle the bucket at the moment of the 429, then clear it as before
        super().on_throttled()

    async def acquire(self, *, cancel: bool = False) -> None:
        floor = 0.0 if cancel else self.reserve_tokens
        waited = False
        while True:
            self._refill()
            if self.tokens + 1e-9 >= floor + 1.0:
                self.tokens -= 1.0
                if cancel:
                    self.cancels += 1
                elif waited:
                    self.deferred += 1
                return
            waited = True
            await asyncio.sleep((floor + 1.0 - self.tokens) / self.rate)

    def headroom(self) -> float:
        """Share of the non-reserved budget left, 0..1 (see UsClient.rate_headroom)."""
        self._refill()
        budget = self.capacity - self.reserve_tokens
        if budget <= 0:
            return 0.0
        return min(1.0, max(0.0, (self.tokens - self.reserve_tokens) / budget))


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
                 transport: httpx.AsyncBaseTransport | None = None, *,
                 io_log: Callable[[dict], None] | None = None,
                 scrubber: Scrubber | None = None,
                 guard_release: Callable[[dict], None] | None = None,
                 kill_check: Callable[[], str | None] | None = None) -> None:
        self.s = settings
        self.signer = signer
        self.guard_check = guard_check
        # Gives back the guard's reservation for an order that was checked but not placed (a
        # preview). Without it, a preview's worst case stays reserved until the next sync.
        self.guard_release = guard_release
        # Rechecked after the semaphore and rate-limiter waits, right before a create goes on the
        # wire: a kill file that appears while a create waits stops it (Codex audit #2, Dec 9).
        self.kill_check = kill_check
        # Raw I/O: one record per HTTP attempt (sanitized request, full response body). The
        # callable receives plain dicts; headers are never part of a record.
        self.io_log = io_log
        self.scrubber = scrubber
        self._limiter = CancelLaneLimiter(settings.requests_per_second, settings.cancel_reserve)
        self._sem = asyncio.Semaphore(settings.max_concurrency)
        # Cancels have their own slots, so requests in flight cannot hold them up.
        self._cancel_sem = asyncio.Semaphore(settings.max_concurrency)
        self._http = httpx.AsyncClient(
            timeout=settings.timeout_s, transport=transport, follow_redirects=False,
            headers={"User-Agent": settings.user_agent, "Accept": "application/json"})
        self.log = CallLog()

    async def __aenter__(self) -> UsClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._http.aclose()

    def rate_headroom(self) -> float:
        """Share of the non-reserved request budget available right now, 0..1.

        The bucket holds capacity tokens; the top cancel_reserve share is kept for cancels.
        Headroom is (tokens - reserve) / (capacity - reserve), clamped to 0..1: 1.0 when the
        bucket is full, 0.0 once non-cancel traffic has drawn it down to the reserve (cancels
        may still use the reserve). It refills at the current rate, so a 429 slow-down
        (tokens cleared to 0) reads 0.0 until the bucket refills.
        """
        return self._limiter.headroom()

    def rate_stats(self) -> dict[str, float | int]:
        """Bucket state for the dashboard and reports."""
        headroom = self.rate_headroom()
        lim = self._limiter
        return {"tokens": round(lim.tokens, 3), "capacity": lim.capacity,
                "reserve": round(lim.reserve_tokens, 3), "rate": lim.rate,
                "headroom": round(headroom, 4), "throttled": self.log.throttled,
                "deferred": lim.deferred, "cancels": lim.cancels}

    # ---- transport ----------------------------------------------------------------------

    def _emit(self, method: str, path: str, params, body, attempt: int, cancel: bool,
              t_wall: float, t0: float, status: int | None, text: str | None,
              error: str | None) -> None:
        if self.io_log is None:
            return
        sc = self.scrubber
        self.io_log({
            "method": method, "path": path, "query": [list(p) for p in params or []],
            "body": redact(body) if body is not None else None, "attempt": attempt,
            "lane": "cancel" if cancel else "default", "status": status,
            "resp": (sc.text(text) if sc is not None else text) if text is not None else None,
            "outcome": "transport_error" if error else "http", "error": error,
            "send_t": round(t_wall, 6), "ms": round((time.perf_counter() - t0) * 1000, 3),
        })

    async def _once(self, method: str, base: str, path: str, *, keyed: bool,
                    params: list[tuple[str, str]] | None, body: dict | None,
                    cancel: bool = False, attempt: int = 0,
                    idem_key: str | None = None,
                    pre_send: Callable[[], None] | None = None) -> httpx.Response:
        headers = {}
        if keyed:
            if self.signer is None:
                raise RuntimeError("this call needs credentials (no signer)")
            headers = self.signer.headers(method, path)
            if self.scrubber is not None:
                self.scrubber.add_signature(headers.get("X-PM-Signature"))
        if idem_key is not None:
            headers["Idempotency-Key"] = idem_key  # sent only; never in a record or a log
        sem = self._cancel_sem if cancel else self._sem
        async with sem:
            await self._limiter.acquire(cancel=cancel)
            if pre_send is not None:
                pre_send()            # may raise: nothing has been sent
            t_wall, t0 = time.time(), time.perf_counter()
            try:
                r = await self._http.request(method, base + path, params=params, json=body,
                                             headers=headers)
            except httpx.TransportError as e:
                self._emit(method, path, params, body, attempt, cancel, t_wall, t0, None,
                           None, f"{type(e).__name__}: {e}")
                raise
            wire = (time.perf_counter() - t0) * 1000
            WIRE_MS.set(wire)
            self.log.add(method, path, r.status_code, wire)
            self._emit(method, path, params, body, attempt, cancel, t_wall, t0, r.status_code,
                       r.text, None)
        if r.status_code == 429:
            self.log.throttled += 1
            self._limiter.on_throttled()
        elif r.status_code < 400:
            self._limiter.on_success()
        return r

    async def _call(self, method: str, path: str, *, keyed: bool = True, public: bool = False,
                    params: list[tuple[str, str]] | None = None, body: dict | None = None,
                    retry: bool = True, cancel: bool = False,
                    idem_key: str | None = None,
                    pre_send: Callable[[], None] | None = None) -> Any:
        base = self.s.gateway_base if public else self.s.api_base
        attempts = self.s.max_retries + 1 if retry else 1
        last: Exception | None = None
        for attempt in range(attempts):
            try:
                r = await self._once(method, base, path, keyed=keyed, params=params, body=body,
                                     cancel=cancel, attempt=attempt, idem_key=idem_key,
                                     pre_send=pre_send)
            except httpx.TransportError as e:
                if not retry:
                    raise OrderStateUnknown(f"{method} {path}: {e!r}") from e
                last = e
            else:
                if 200 <= r.status_code < 300 or (retry and r.status_code < 400):
                    return self._json(r, method, path, retry)
                if not retry and r.status_code < 400:
                    # a create or modify answered 1xx or 3xx is not a success, and the order may
                    # already be placed (audit W6-7): reconcile before acting again
                    raise OrderStateUnknown(f"{method} {path}: HTTP {r.status_code}, not a success")
                if r.status_code not in RETRY_STATUS or not retry:
                    # any 5xx on a create or modify (a Cloudflare 520 too) may have placed it
                    # (council review, Dec 10): reconcile before acting again
                    if not retry and (r.status_code in UNKNOWN_STATUS or r.status_code >= 500):
                        raise OrderStateUnknown(f"{method} {path}: HTTP {r.status_code}")
                    raise ApiError(r.status_code, self._text(r), path)
                last = ApiError(r.status_code, self._text(r), path)
            if attempt + 1 < attempts:
                await asyncio.sleep(max(1.0 if isinstance(last, ApiError) and last.status == 429
                                        else 0.0, random.uniform(0, 0.25 * 2**attempt)))
        assert last is not None
        raise last

    def _text(self, r: httpx.Response) -> str:
        """A response body as an error carries it: registered secrets removed (a reject may echo
        what we sent, and the app logs error bodies)."""
        return self.scrubber.text(r.text) if self.scrubber is not None else r.text

    def _json(self, r: httpx.Response, method: str, path: str, retry: bool) -> Any:
        if not r.content:
            return None
        try:
            return r.json()
        except ValueError as e:   # an HTML or truncated 2xx: the create's outcome is unknown
            if not retry:
                raise OrderStateUnknown(f"{method} {path}: HTTP {r.status_code}, body not JSON"
                                        ) from e
            raise ApiError(r.status_code, self._text(r), path) from e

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
        """Price an order without placing it. It is held to the same guard as a create (audit
        W6-6). Nothing is placed, so the guard's reservation for it is given back at once."""
        self._check(req)
        if self.guard_release is not None:
            self.guard_release(req)
        return await self._call("POST", "/v1/order/preview", body={"request": req})

    # ---- orders (keyed, write) ----------------------------------------------------------

    def _check(self, req: dict) -> None:
        if self.guard_check is None:
            raise RuntimeError("no pre-trade guard configured; refusing to send an order")
        self.guard_check(req)

    async def create(self, req: dict) -> dict:
        self._check(req)

        def killed_gate() -> None:
            why = self.kill_check() if self.kill_check is not None else None
            if why:
                raise SendAborted(f"not sent: {why}")
        # One key per logical call, passed to every attempt of it (uuid4, as the docs ask).
        try:
            r = await self._call("POST", "/v1/orders", body=req, retry=False,
                                 idem_key=str(uuid.uuid4()), pre_send=killed_gate)
        except SendAborted:
            if self.guard_release is not None:   # never sent: give back its reservation
                self.guard_release(req)
            raise
        if r is None:
            # a 2xx with no body carries no order id: placed or not, the order cannot be tracked
            raise OrderStateUnknown("POST /v1/orders: HTTP 2xx with an empty body, no order id")
        if not isinstance(r, dict) or not r.get("id"):
            # A 2xx whose JSON has no order id: the venue may have placed it, but we can't track
            # it, so it's an unknown state like an empty body (Codex audit #8, Dec 9).
            raise OrderStateUnknown(
                f"POST /v1/orders: HTTP 2xx without an order id: {str(r)[:200]}")
        return r

    async def modify(self, order_id: str, req: dict, intent: str) -> None:
        """Cancel-replace. v1 modify has no intent field; the guard needs it."""
        self._check({**req, "intent": intent})
        await self._call("POST", f"/v1/order/{order_id}/modify", body=req, retry=False,
                         idem_key=str(uuid.uuid4()))

    async def cancel(self, order_id: str, slug: str) -> None:
        await self._call("POST", f"/v1/order/{order_id}/cancel", body={"marketSlug": slug},
                         cancel=True)

    async def cancel_all(self, slugs: list[str] | None = None) -> list[str]:
        r = await self._call("POST", "/v1/orders/open/cancel", body={"slugs": slugs or []},
                             cancel=True)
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
