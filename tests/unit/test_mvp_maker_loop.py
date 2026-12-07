"""The MVP maker's live loop against a fake venue: the safety paths before real money.

Covers placing at the touch, idempotent ticks, requoting on a touch move, pulling quotes
on a stale book, cancel-all on a window roll, on shutdown and on the kill file, the guard
blocking an over-budget order, and stopping (with cleanup) on an unknown order state.
"""
import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import pytest

from risk.guard import Caps, Guard
from strategy.mvp_maker import EventLog, Maker, MakerParams
from venues.pm_us.client import OrderStateUnknown

T0 = 1796000000.0          # a fixed clock; windows are placed around it
P = MakerParams(asset="btc", horizon="5m", contracts=1.0, min_seconds_left=60,
                min_seconds_after_open=20, requote_interval_s=0.0, edge_ticks=0,
                max_spread_ticks=10, min_abs_moneyness=0.20, max_abs_moneyness=0.40,
                max_book_age_s=3.0)


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def market(slug: str, start: float) -> dict:
    return {"slug": slug, "status": "MARKET_STATUS_OPEN", "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 0.01, "feeCoefficient": 0.11,
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                                "asset": {"symbol": "btc"}, "horizon": "5m",
                                "windowStart": iso(start), "windowEnd": iso(start + 300)}}


class FakeVenue:
    """Just enough of UsClient for Maker: account reads, book, create, cancel."""

    def __init__(self, clock: list[float], guard: Guard) -> None:
        self.clock, self.guard = clock, guard
        self.markets_list = [market("cpc-btc-updown-5m-a", T0 - 100)]
        self.bid, self.ask, self.book_lag = 0.74, 0.75, 0.2
        self.orders: list[dict] = []
        self.cash = 20.0
        self.n = 0
        self.created: list[dict] = []
        self.cancel_all_calls: list[list[str]] = []
        self.on_create = None
        self.fail_create: Exception | None = None

    async def markets(self, **kw) -> list[dict]:
        return self.markets_list

    async def balances(self) -> list[dict]:
        return [{"currency": "USD", "currentBalance": self.cash}]

    async def open_orders(self, slugs: list[str]) -> list[dict]:
        return [dict(o) for o in self.orders if o["marketSlug"] in slugs]

    async def positions(self) -> dict:
        return {}

    async def book(self, slug: str) -> dict:
        return {"bids": [{"px": {"value": f"{self.bid}"}, "qty": "300"}],
                "offers": [{"px": {"value": f"{self.ask}"}, "qty": "300"}],
                "transactTime": iso(self.clock[0] - self.book_lag)}

    async def create(self, req: dict) -> dict:
        self.guard.check(req)                     # what UsClient._check does
        if self.fail_create:
            raise self.fail_create
        self.n += 1
        o = {"id": f"o{self.n}", "marketSlug": req["marketSlug"], "intent": req["intent"],
             "price": dict(req["price"]), "quantity": req["quantity"]}
        self.orders.append(o)
        self.created.append(req)
        if self.on_create:
            self.on_create()
        return {"id": o["id"]}

    async def cancel(self, order_id: str, slug: str) -> None:
        self.orders = [o for o in self.orders if o["id"] != order_id]

    async def cancel_all(self, slugs: list[str] | None = None) -> list[str]:
        self.cancel_all_calls.append(list(slugs or []))
        gone = [o["id"] for o in self.orders if not slugs or o["marketSlug"] in slugs]
        self.orders = [o for o in self.orders if o["id"] not in gone]
        return gone


@pytest.fixture
def setup(tmp_path: Path, monkeypatch):
    clock = [T0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, "unverified")
    venue = FakeVenue(clock, guard)
    maker = Maker(venue, guard, P, "unverified", EventLog(tmp_path / "ev"))
    return clock, venue, maker, guard, tmp_path


def events(tmp_path: Path) -> list[dict]:
    return [json.loads(x) for f in sorted((tmp_path / "ev").glob("*.jsonl"))
            for x in f.read_text().splitlines()]


def prices(venue: FakeVenue) -> list[tuple[str, str]]:
    return [(o["intent"], o["price"]["value"]) for o in venue.orders]


def test_joins_the_bid_post_only_and_repeated_ticks_do_nothing(setup):
    clock, venue, maker, *_ = setup
    asyncio.run(maker.tick())
    assert prices(venue) == [("ORDER_INTENT_BUY_LONG", "0.74")]
    assert venue.created[0]["participateDontInitiate"] is True
    assert venue.created[0]["quantity"] == 1.0
    asyncio.run(maker.tick())
    assert len(venue.created) == 1 and len(venue.orders) == 1


def test_touch_move_replaces_the_quote(setup):
    clock, venue, maker, *_ = setup
    asyncio.run(maker.tick())
    venue.bid, venue.ask = 0.76, 0.77
    asyncio.run(maker.tick())
    assert prices(venue) == [("ORDER_INTENT_BUY_LONG", "0.76")]


def test_stale_book_pulls_quotes(setup):
    clock, venue, maker, guard, tmp = setup
    asyncio.run(maker.tick())
    assert venue.orders
    venue.book_lag = 10.0
    asyncio.run(maker.tick())
    assert venue.orders == []
    assert events(tmp)[-1]["why"] == "stale book"


def test_leaving_the_band_pulls_quotes(setup):
    clock, venue, maker, *_ = setup
    asyncio.run(maker.tick())
    venue.bid, venue.ask = 0.50, 0.51            # mid 0.505: too near 50c
    asyncio.run(maker.tick())
    assert venue.orders == []


def test_window_roll_cancels_the_old_window(setup):
    clock, venue, maker, *_ = setup
    asyncio.run(maker.tick())
    venue.markets_list.append(market("cpc-btc-updown-5m-b", T0 + 200))
    clock[0] = T0 + 230                          # window b, 30 s after its open
    asyncio.run(maker.tick())
    assert ["cpc-btc-updown-5m-a"] in venue.cancel_all_calls
    assert [o["marketSlug"] for o in venue.orders] == ["cpc-btc-updown-5m-b"]


def test_guard_blocks_an_order_over_budget(setup, tmp_path):
    clock, venue, maker, guard, tmp = setup
    object.__setattr__(guard.caps, "max_loss_usd", 0.50)   # a bid at 0.74 can lose 0.74
    asyncio.run(maker.tick())
    assert venue.orders == []
    assert maker.stats["guard_blocked"] == 1
    assert any(e["kind"] == "guard_blocked" for e in events(tmp))


def test_kill_file_stops_the_run_and_cancels_everything(setup):
    clock, venue, maker, guard, tmp = setup
    venue.on_create = lambda: guard.caps.kill_file.touch()
    out = asyncio.run(maker.run(duration_s=5.0))
    assert venue.orders == []
    assert venue.cancel_all_calls[-1] == ["cpc-btc-updown-5m-a"]
    kinds = [e["kind"] for e in events(tmp)]
    assert "killed" in kinds and kinds[-1] == "stop"
    assert out["placed"] == 1


def test_unknown_order_state_stops_and_cleans_up(setup):
    clock, venue, maker, guard, tmp = setup
    asyncio.run(maker.tick())                    # learn the window first
    venue.orders.clear()
    venue.fail_create = OrderStateUnknown("timeout after send")
    with pytest.raises(OrderStateUnknown):
        asyncio.run(maker.run(duration_s=5.0))
    assert venue.cancel_all_calls[-1] == ["cpc-btc-updown-5m-a"]
    kinds = [e["kind"] for e in events(tmp)]
    assert "unknown_state" in kinds and kinds[-1] == "stop"


def test_shutdown_cancels_resting_orders(setup):
    clock, venue, maker, *_ = setup

    async def go():
        task = asyncio.create_task(maker.run(duration_s=None))
        for _ in range(50):
            await asyncio.sleep(0)
            if venue.orders:
                break
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    assert venue.orders == []
