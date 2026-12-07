"""Cancel lane, rate headroom and 429 interplay for the Polymarket US client (plan 7.7, KS 8)."""

from __future__ import annotations

import asyncio
import base64
import tomllib
from pathlib import Path

import httpx
import pytest

from venues.pm_us.auth import Signer
from venues.pm_us.client import (
    ApiError,
    CancelLaneLimiter,
    UsClient,
    UsSettings,
)

SECRET = base64.b64encode(bytes(range(32))).decode()
CANCEL_ALL = "/v1/orders/open/cancel"
OPEN = "/v1/orders/open"
CONFIG = Path(__file__).resolve().parents[2] / "config" / "live_us.toml"


class Clock:
    """A clock the test moves by hand (used where no request waits on the bucket)."""

    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def settings(rps: float = 10.0, sem: int = 20, retries: int = 0,
             reserve: float = 0.4) -> UsSettings:
    return UsSettings("https://api.test", "https://gw.test", "wss://api.test", rps, sem,
                      5.0, retries, "test", reserve)


def client(handler, **kw) -> UsClient:
    return UsClient(settings(**kw), Signer.from_secret("kid", SECRET), lambda req: None,
                    httpx.MockTransport(handler))


def ok(req: httpx.Request) -> httpx.Response:
    if req.url.path == CANCEL_ALL:
        return httpx.Response(200, json={"canceledOrderIds": ["o1"]})
    return httpx.Response(200, json={"orders": []})


# ---- settings ----------------------------------------------------------------------------

def test_cancel_reserve_defaults_when_config_has_no_key():
    cfg = {"us": {"api_base": "a", "gateway_base": "g", "ws_base": "w",
                  "requests_per_second": 10.0, "max_concurrency": 4, "timeout_s": 10.0,
                  "max_retries": 3, "user_agent": "x"}}
    s = UsSettings.from_config(cfg)
    assert s.cancel_reserve == 0.4
    cfg["us"]["cancel_reserve"] = 0.25
    assert UsSettings.from_config(cfg).cancel_reserve == 0.25
    del cfg["us"]["timeout_s"]
    with pytest.raises(KeyError):
        UsSettings.from_config(cfg)


def test_live_config_loads_with_default_reserve():
    s = UsSettings.from_config(tomllib.loads(CONFIG.read_text()))
    # Dec 7: Cloudflare 429 at ~5.7 req/s sustained
    assert s.cancel_reserve == 0.4 and s.requests_per_second == 4.0


def test_reserve_must_be_a_fraction_below_one():
    with pytest.raises(ValueError):
        settings(reserve=1.0)
    with pytest.raises(ValueError):
        settings(reserve=-0.1)
    with pytest.raises(ValueError):
        CancelLaneLimiter(10.0, reserve=1.2)


# ---- headroom math (fake clock, no waiting) -------------------------------------------------

def _lim(tokens: float, reserve: float = 0.4, rate: float = 10.0) -> CancelLaneLimiter:
    clk = Clock()
    lim = CancelLaneLimiter(rate, reserve, clock=clk)
    lim.tokens = tokens
    return lim


def test_headroom_full_bucket_is_one_and_reserve_is_zero():
    lim = _lim(10.0)
    assert lim.capacity == 10.0 and lim.reserve_tokens == 4.0
    assert lim.headroom() == 1.0


def test_headroom_is_share_of_the_non_reserved_budget():
    assert _lim(7.0).headroom() == pytest.approx(0.5)      # (7 - 4) / (10 - 4)
    assert _lim(8.5).headroom() == pytest.approx(0.75)


def test_headroom_clamps_at_zero_inside_the_reserve():
    assert _lim(4.0).headroom() == 0.0   # at the reserve
    assert _lim(1.0).headroom() == 0.0   # cancels have drawn into the reserve


def test_headroom_with_zero_reserve_is_plain_token_share():
    assert _lim(5.0, reserve=0.0).headroom() == pytest.approx(0.5)


def test_headroom_refills_at_the_rate_without_consuming():
    clk = Clock()
    lim = CancelLaneLimiter(10.0, 0.4, clock=clk)
    lim.tokens = 4.0
    clk.t += 0.3                              # +3 tokens at 10 per second
    assert lim.headroom() == pytest.approx(0.5)
    assert lim.tokens == pytest.approx(7.0)   # headroom read did not take a token


# ---- cancel lane (real clock, small bucket) ----------------------------------------------------

async def test_cancel_is_not_queued_behind_waiting_requotes():
    c = client(ok, rps=10.0, sem=20)
    async with c:
        await asyncio.gather(*[c.open_orders() for _ in range(6)])   # 10 -> 4 tokens
        pending = [asyncio.create_task(c.open_orders()) for _ in range(3)]
        await asyncio.sleep(0.01)
        ids = await asyncio.wait_for(c.cancel_all(["s"]), 0.05)      # takes a reserve token
        assert ids == ["o1"]
        assert not any(t.done() for t in pending)  # still waiting for the reserve
        await asyncio.gather(*pending)             # they go once the bucket refills
    assert c.rate_stats()["deferred"] >= 1


async def test_non_cancel_stops_at_the_reserve_and_cancels_use_all_of_it():
    c = client(ok, rps=10.0, sem=20)
    async with c:
        await asyncio.gather(*[c.open_orders() for _ in range(6)])
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(c.open_orders(), 0.05)   # would dip into the reserve
        for _ in range(4):                                  # cancels take the reserve
            await asyncio.wait_for(c.cancel_all(["s"]), 0.05)
        assert c.rate_headroom() == pytest.approx(0.0, abs=0.01)
        assert c.rate_stats()["cancels"] == 4


async def test_limiter_lane_order_on_a_drawn_down_bucket():
    lim = CancelLaneLimiter(10.0, 0.4)
    for _ in range(6):
        await lim.acquire()
    waiter = asyncio.create_task(lim.acquire())
    await asyncio.sleep(0.01)
    await asyncio.wait_for(lim.acquire(cancel=True), 0.05)
    await asyncio.wait_for(lim.acquire(cancel=True), 0.05)
    await asyncio.wait_for(lim.acquire(cancel=True), 0.05)
    await asyncio.wait_for(lim.acquire(cancel=True), 0.05)   # the last reserve token
    assert not waiter.done()
    await asyncio.wait_for(waiter, 2.0)
    assert lim.cancels == 4 and lim.deferred == 1


async def test_cancel_does_not_wait_for_a_request_holding_the_slot():
    entered, release = asyncio.Event(), asyncio.Event()

    async def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == OPEN:
            entered.set()
            await release.wait()
            return httpx.Response(200, json={"orders": []})
        return ok(req)

    c = client(handler, rps=50.0, sem=1)   # one request slot for everything but cancels
    async with c:
        blocker = asyncio.create_task(c.open_orders())
        await asyncio.wait_for(entered.wait(), 1.0)
        assert await asyncio.wait_for(c.cancel_all(["s"]), 1.0) == ["o1"]
        assert not blocker.done()
        release.set()
        await blocker


# ---- 429 interplay ----------------------------------------------------------------------------

async def test_429_on_a_cancel_halves_the_rate_and_clears_the_bucket():
    def throttle(req: httpx.Request) -> httpx.Response:
        if req.url.path == CANCEL_ALL:
            return httpx.Response(429, text="slow down")
        return ok(req)

    c = client(throttle, rps=10.0)   # no retries: the 429 surfaces at once
    async with c:
        with pytest.raises(ApiError):
            await c.cancel_all(["s"])
        assert c._limiter.rate == 5.0
        assert c.log.throttled == 1
        assert c.rate_headroom() == 0.0
        stats = c.rate_stats()
        assert stats["throttled"] == 1 and stats["rate"] == 5.0


async def test_cancel_retried_after_429_still_succeeds():
    calls = {"n": 0}

    def once_throttled(req: httpx.Request) -> httpx.Response:
        if req.url.path == CANCEL_ALL:
            calls["n"] += 1
            if calls["n"] == 1:
                return httpx.Response(429, text="slow down")
        return ok(req)

    c = client(once_throttled, rps=10.0, retries=1)
    async with c:
        assert await c.cancel_all(["s"]) == ["o1"]
    assert calls["n"] == 2 and c._limiter.rate == 5.0 and c.log.throttled == 1


async def test_429_on_a_create_is_not_retried_and_throttles_the_bucket():
    def throttle(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text="slow down")

    c = UsClient(settings(rps=10.0, retries=3), Signer.from_secret("kid", SECRET),
                 lambda req: None, httpx.MockTransport(throttle))
    async with c:
        with pytest.raises(ApiError):
            await c.create({"marketSlug": "s"})
    assert c.log.throttled == 1 and c._limiter.rate == 5.0


def test_client_exposes_reserve_and_headroom_from_settings():
    c = UsClient(settings(rps=25.0, reserve=0.4), signer=None, transport=httpx.MockTransport(ok))
    assert c._limiter.reserve_tokens == pytest.approx(10.0)
    assert c.rate_headroom() == pytest.approx(1.0)
    stats = c.rate_stats()
    assert set(stats) == {"tokens", "capacity", "reserve", "rate", "headroom", "throttled",
                          "deferred", "cancels"}
    assert stats["capacity"] == 25.0 and stats["reserve"] == 10.0
