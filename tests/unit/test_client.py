import json

import httpx
import pytest

from config import loader
from venues.pm_intl_ro.client import HttpSettings, IntlReadOnlyClient


def settings():
    s = HttpSettings.from_config(loader.load("research"))
    return HttpSettings(**{**s.__dict__, "requests_per_second": 1000.0, "max_retries": 3})


async def test_trade_pagination_and_retry(monkeypatch):
    monkeypatch.setattr("venues.pm_intl_ro.client.random.uniform", lambda a, b: 0.0)
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        assert req.method == "GET"
        assert "Authorization" not in req.headers
        cur = req.url.params.get("cursor")
        if len(calls) == 1:
            return httpx.Response(429)
        if cur is None:
            assert req.url.params["taker_only"] == "false"
            body = {"data": [{"i": 1}], "pagination": {"has_more": True, "next_cursor": "c2"}}
        else:
            assert cur == "c2"
            body = {"data": [{"i": 2}], "pagination": {"has_more": False}}
        return httpx.Response(200, content=json.dumps(body))

    async with IntlReadOnlyClient(settings(), transport=httpx.MockTransport(handler)) as c:
        rows = await c.get_trades("0xabc", taker_only=False)
    assert rows == [{"i": 1}, {"i": 2}]
    assert len(calls) == 3


async def test_non_retryable_error_raises():
    def handler(req):
        return httpx.Response(404)

    async with IntlReadOnlyClient(settings(), transport=httpx.MockTransport(handler)) as c:
        with pytest.raises(httpx.HTTPStatusError):
            await c.get_event_by_slug("nope")


async def test_missing_event_is_none():
    async with IntlReadOnlyClient(
        settings(), transport=httpx.MockTransport(lambda r: httpx.Response(200, content="[]"))
    ) as c:
        assert await c.get_event_by_slug("btc-updown-5m-0") is None


def test_rate_limiter_halves_on_throttle_and_recovers():
    from venues.pm_intl_ro.client import RateLimiter

    rl = RateLimiter(8.0, min_rate=1.0, recover_after=2)
    rl.on_throttled()
    rl.on_throttled()
    assert rl.rate == 2.0 and rl.slowdowns == 2 and rl.lowest_rate == 2.0
    for _ in range(4):
        rl.on_success()
    assert rl.rate == pytest.approx(2.0 * 1.1 * 1.1)
    for _ in range(200):
        rl.on_success()
    assert rl.rate == 8.0


async def test_429_counted_in_stats(monkeypatch):
    monkeypatch.setattr("venues.pm_intl_ro.client.random.uniform", lambda a, b: 0.0)
    n = {"i": 0}

    def handler(req):
        n["i"] += 1
        return httpx.Response(429) if n["i"] == 1 else httpx.Response(200, content="[]")

    async with IntlReadOnlyClient(settings(), transport=httpx.MockTransport(handler)) as c:
        await c.get_event_by_slug("x")
        assert c.stats.throttled_429 == 1 and c.stats.retries == 1 and c.stats.requests == 2
