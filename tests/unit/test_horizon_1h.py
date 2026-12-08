"""1-hour windows for the live app (docs/plan_1h_test.md, build step)."""
import asyncio
from datetime import UTC, datetime

import pytest

from cli import _asset_params
from config import loader
from venues.pm_us.markets import horizon_seconds, slug_for, window_at


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class OneMarket:
    def __init__(self, asset: str, horizon: str, start: float, length: float):
        self.asked: list[str] = []
        self.doc = {"slug": slug_for(asset, horizon, start), "assetPriceTerms": {
            "marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN", "asset": {"symbol": asset},
            "horizon": horizon, "windowStart": _iso(start), "windowEnd": _iso(start + length)}}

    async def market(self, slug):
        self.asked.append(slug)
        return self.doc if slug == self.doc["slug"] else None


def test_horizon_seconds_knows_1h_and_refuses_1d():
    assert horizon_seconds("5m") == 300 and horizon_seconds("1h") == 3600
    with pytest.raises(ValueError):
        horizon_seconds("1d")   # daily windows start at 17:00 ET, not UTC midnight


def test_window_at_finds_the_hour_window_and_the_next_one():
    start = datetime(2026, 12, 8, 3, 0, tzinfo=UTC).timestamp()
    c = OneMarket("xrp", "1h", start, 3600)
    w = asyncio.run(window_at(c, "xrp", "1h", start + 1234))
    assert w is not None and w.start == start and w.end == start + 3600
    assert c.asked == ["cpcxrp-xrp-updown-1h-2026-12-08-0300z"]
    asyncio.run(window_at(c, "xrp", "1h", start + 1234, ahead=1))
    assert c.asked[-1] == "cpcxrp-xrp-updown-1h-2026-12-08-0400z"


def test_asset_params_layers_live_1h_on_the_alt_block():
    cfg = loader.load("live_us")
    p = _asset_params(cfg, "xrp", "1h")
    assert p.asset == "xrp" and p.horizon == "1h" and p.horizon_s == 3600
    assert p.stop_quoting_s == cfg["live_1h"]["stop_quoting_s"]
    assert p.q_max == cfg["live_alt"]["q_max"]                 # alt settings kept underneath
    five = _asset_params(cfg, "xrp")
    assert five.horizon == cfg["live_alt"]["horizon"]          # no flag: unchanged
    assert _asset_params(cfg, "btc").horizon == cfg["live"].get("horizon", "5m")
