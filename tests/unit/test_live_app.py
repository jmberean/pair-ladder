"""The live maker's loop against a fake venue and a fake index feed."""
import asyncio
import json
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ledger.fees import us_taker_fee
from ledger.store import Ledger
from metadata.monitor import extract_rule_snapshot, snapshot_regime_id
from risk.guard import Caps, Guard
from strategy.live import calendar, kpi
from strategy.live.app import (
    WIND_DOWN_DONE,
    YOUNG_ORDER_S,
    Fill,
    LiveApp,
    Order,
)
from strategy.live.cash import position_flow
from strategy.live.exits import net_fee_per_contract
from strategy.live.params import LiveParams
from strategy.live.quoter import Want
from strategy.mvp_maker import EventLog
from venues.pm_us.books import VenueBooks
from venues.pm_us.client import WIRE_MS, ApiError
from venues.pm_us.markets import slug_for
from venues.pm_us.venue_checks import good_till_iso, parse_time

T0 = 1796000000.0            # window start; the clock starts 100 s in
SLUG = "cpc-btc-updown-5m-2026-11-29-1013z"
K = 90000.0
_K_MONEY = {"value": str(K), "currency": "USD"}  # the wire shape of priceToBeat (Dec 7)


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def market(status="MARKET_STATUS_OPEN", resolved_up=None, *,
           slug=SLUG, start=T0, end=T0 + 300, tick=0.01, fee=0.11) -> dict:
    m = {"slug": slug, "status": status, "orderPriceMinTickSize": tick, "minimumTradeQty": 0.01,
         "feeCoefficient": fee, "outcomes": ["Yes", "No"],
         "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                             "asset": {"symbol": "btc"}, "horizon": "5m", "priceToBeat": _K_MONEY,
                             "windowStart": iso(start), "windowEnd": iso(end)}}
    if resolved_up is not None:
        m["status"] = "MARKET_STATUS_RESOLVED"
        m["outcomePrices"] = ["1", "0"] if resolved_up else ["0", "1"]
    return m


class FakeFeed:
    def __init__(self, clock):
        self.clock, self.level = clock, K * (1 + 3e-4)
        self.n_ret, self.var_ewma, self.books = 100, (0.7e-4) ** 2, {}

    @property
    def now_t(self):
        return self.clock[0]

    def staleness(self, now, a, b):
        return None

    def s_e_bp(self):
        return 0.2

    def sigma(self, lo, hi):
        return 0.7e-4

    def move_bp(self, now, w):
        return 0.0

    def i_hat(self):
        return self.level

    def print_at(self, t):
        return self.level if t <= self.clock[0] else None

    def mean_prints(self, last):
        return K

    def last_resid_bp(self, n):
        return [0.1, -0.1, 0.1]

    async def run(self):
        await asyncio.sleep(3600)


class FakeStream:
    def __init__(self):
        self.subs = []
        self.removed = []

    async def add(self, kind, slugs):
        self.subs.append((kind, tuple(slugs)))
        return [f"rid-{len(self.subs)}"]

    async def remove(self, rid):
        self.removed.append(rid)

    async def run(self):
        await asyncio.sleep(3600)


class FakeVenue:
    """Open orders, positions and cash; post-only against its own touch; good-till-date
    expiry on the test clock; `convention` is the price a short intent carries."""

    def __init__(self, guard, clock, convention="yes", gtd_ok=True, post_only=True):
        self.guard, self.clock, self.orders, self.n, self.pos = guard, clock, [], 0, 0.0
        self.convention, self.gtd_ok, self.post_only = convention, gtd_ok, post_only
        self.cash, self.market_doc = 35.0, market()
        self.cancel_all_calls, self.created, self.docs = [], [], {}
        self.open_orders_calls = self.positions_calls = self.balances_calls = 0
        self.order_calls = 0
        self.bid, self.ask = 0.74, 0.75
        self.lag_cash, self.cash_lag, self.unlisted = False, [], set()
        self.pos_shown = None                     # positions listing that lags: shown instead

    def _expire(self):
        for o in list(self.orders):
            if o.get("gtt") is not None and self.clock[0] >= o["gtt"]:
                self.orders.remove(o)
                self.docs[o["id"]]["state"] = "ORDER_STATE_EXPIRED"

    def _up(self, intent, px):
        if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_LONG"):
            return px
        return px if self.convention == "yes" else round(1 - px, 2)

    async def market(self, slug):
        if slug in self.unlisted:
            raise ApiError(404, '{"message":"not found"}', f"/v1/markets/{slug}")
        return self.market_doc

    def post_cash(self):                      # the venue posts the lagged cash movements
        self.cash += sum(self.cash_lag)
        self.cash_lag.clear()

    async def balances(self):
        self.balances_calls += 1
        return [{"currency": "USD", "currentBalance": self.cash}]

    async def open_orders(self, slugs):
        self.open_orders_calls += 1
        self._expire()
        return [{k: v for k, v in o.items() if k != "gtt"} for o in self.orders]

    async def order(self, oid):
        self.order_calls += 1
        self._expire()
        return dict(self.docs.get(oid, {}))

    async def positions(self):
        self.positions_calls += 1
        pos = self.pos if self.pos_shown is None else self.pos_shown
        return {SLUG: {"netPositionDecimal": str(pos)}} if pos else {}

    async def create(self, req):
        self.guard.check(req)
        self.created.append(req)
        gtt = None
        if req["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE":
            if not self.gtd_ok:
                raise ApiError(400, '{"message":"invalid goodTillTime"}', "/v1/orders")
            gtt = parse_time(req["goodTillTime"])
        self.n += 1
        oid = f"o{self.n}"
        intent, qty = req["intent"], float(req["quantity"])
        up = self._up(intent, float(req["price"]["value"]))
        sells_up = intent in ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_BUY_SHORT")
        crosses = up <= self.bid if sells_up else up >= self.ask
        self.docs[oid] = {"id": oid, "state": "ORDER_STATE_NEW", "cumQuantity": "0"}
        if crosses and self.post_only and req["participateDontInitiate"]:
            raise ApiError(400, '{"message":"order would cross (participateDontInitiate)"}',
                           "/v1/orders")
        o = {"id": oid, "marketSlug": req["marketSlug"], "intent": intent,
             "price": dict(req["price"]), "quantity": qty, "leavesQuantity": qty,
             "postOnly": req["participateDontInitiate"], "tif": req["tif"], "gtt": gtt}
        self.orders.append(o)
        if crosses:
            self.fill(oid)
            return {"id": oid, "executions": [{"type": "EXECUTION_TYPE_FILL"}]}
        return {"id": oid}

    async def cancel(self, oid, slug):
        self._cancel(oid)

    def _cancel(self, oid):
        if oid in self.docs and any(o["id"] == oid for o in self.orders):
            self.docs[oid]["state"] = "ORDER_STATE_CANCELED"
        self.orders = [o for o in self.orders if o["id"] != oid]

    async def cancel_all(self, slugs=None):
        self.cancel_all_calls.append(slugs)
        ids = [o["id"] for o in self.orders]
        for i in ids:
            self._cancel(i)
        return ids

    def fill(self, oid):                      # the venue fills one of our orders
        o = next(o for o in self.orders if o["id"] == oid)
        self.orders.remove(o)
        qty, intent = float(o["quantity"]), o["intent"]
        buys_up = intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT")
        up = self._up(intent, float(o["price"]["value"]))
        # like the venue: a fill nets against the opposite position, whatever its intent
        flow = position_flow(self.pos, "bid" if buys_up else "ask", up, qty)
        self.pos += qty if buys_up else -qty
        if self.lag_cash:
            self.cash_lag.append(flow)
        else:
            self.cash += flow
        self.docs[oid].update(state="ORDER_STATE_FILLED", cumQuantity=str(qty))


def make_app(tmp_path, clock, config_conv="unverified", checks=False, params=None, **venue_kw):
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, config_conv)
    venue = FakeVenue(guard, clock, **venue_kw)
    books = VenueBooks()
    app = LiveApp(venue, guard, params or LiveParams(), config_conv, EventLog(tmp_path / "ev"),
                  FakeFeed(clock), books, FakeStream(), clock_probe=lambda: (0.0, 0.1))
    asyncio.run(app.clock_check(clock[0]))   # kill switch 12 needs a reading before quoting

    async def sleep(dt):
        clock[0] += dt
    app._sleep = sleep
    if not checks:                     # the older tests: no checks, GTC, shorts off
        app.gtd_checked = app.conv_checked = True
        app.p = replace(app.p, require_gtd=False)
        app.base_p = app.p
    return venue, books, app


@pytest.fixture
def env(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    return clock, venue, books, app


def frame(books, clock, bid=0.74, ask=0.75, state="MARKET_STATE_OPEN", slug=SLUG):
    books.on_frame(int(clock[0] * 1000), {"marketData": {
        "marketSlug": slug, "state": state, "bids": [{"px": {"value": f"{bid}"}, "qty": "300"}],
        "offers": [{"px": {"value": f"{ask}"}, "qty": "300"}]}})


def run(app, clock, n=1):
    for _ in range(n):
        # the live loop runs the NTP check every clock_check_s (off the loop); a test loop that
        # jumps the clock must too, or the reading goes stale (kill switch 12, B8)
        if clock[0] - app._clock_at >= app.p.clock_check_s:
            asyncio.run(app.clock_check(clock[0]))
        asyncio.run(app.tick(clock[0]))


def test_quotes_post_only_bid_once_everything_is_ready(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock, 2)
    assert app.decision.reason is None, app.decision.reason
    d = app.decision
    from strategy.live.quoter import floor_tick
    expect = min(floor_tick(d.r - d.h, 0.01), 0.75, 0.74)     # plan 7.4 bid
    assert [(o["intent"], float(o["price"]["value"]), o["postOnly"]) for o in venue.orders] == \
        [("ORDER_INTENT_BUY_LONG", expect, True)]   # no ask while the convention is unverified
    run(app, clock, 3)
    assert len(venue.orders) == 1                      # stable: no churn


def test_halted_market_or_stale_book_pulls_quotes(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    frame(books, clock, state="MARKET_STATE_HALTED")
    run(app, clock)
    assert venue.orders == [] and app.decision.reason == "market halted"
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    clock[0] += 3.0                                    # no frame for 3 s
    run(app, clock)
    assert venue.orders == [] and "venue book" in app.decision.reason


def test_fill_is_booked_and_window_pnl_settles(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    buy = app.fills[0]
    assert buy.side == "bid" and not buy.exit and buy.price <= 0.74
    assert app.stats["fills"] >= 1
    clock[0] = buy.t + 5.0
    frame(books, clock, bid=0.76, ask=0.77)
    clock[0] += 0.5
    frame(books, clock, bid=0.76, ask=0.77)
    run(app, clock)
    assert buy.markout_c == pytest.approx(100 * (0.765 - buy.price))
    clock[0] = T0 + 330                                       # window over, settled Up
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    # bought Up at px and paid 1; any taker exit sold at its price, less its net fee
    expect = sum(f.qty * ((1 - f.price) if f.side == "bid" else (f.price - 1))
                 - (f.qty * net_fee_per_contract(app._taker_theta(SLUG), app.p.taker_rebate,
                                                 f.qty, f.price) if f.exit else 0.0)
                 for f in app.fills)
    assert app.results[-1]["pnl"] == pytest.approx(expect, abs=1e-4)


def test_operator_stop_cancels_everything(env):
    clock, venue, books, app = env
    frame(books, clock)

    async def go():
        task = asyncio.create_task(app.run(duration_s=None))
        for _ in range(200):
            await asyncio.sleep(0)
            if venue.orders:
                break
        app.stop_request = True
        return await asyncio.wait_for(task, 5)

    out = asyncio.run(go())
    assert venue.orders == [] and venue.cancel_all_calls
    assert out["placed"] >= 1


# ---- venue checks, dead-man orders, orders leaving the book --------------------------------

@pytest.fixture
def checked(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    def build(**kw):
        venue, books, app = make_app(tmp_path, clock, checks=True, **kw)
        return clock, venue, books, app
    return build


def quote_after_checks(clock, books, app):
    frame(books, clock)
    run(app, clock)                     # checks run here (the fake sleep moves the clock)
    frame(books, clock)
    run(app, clock)


@pytest.mark.parametrize("conv", ["yes", "no"])
def test_checks_settle_convention_and_gtd_then_quote_both_sides(checked, conv):
    clock, venue, books, app = checked(convention=conv)
    quote_after_checks(clock, books, app)
    assert app.conv == conv and app.g.convention == conv and app.gtd_on
    assert [c["check"] for c in app.checks] == ["good_till_date", "short_price_convention"]
    by_intent = {o["intent"]: o for o in venue.orders}
    assert set(by_intent) == {"ORDER_INTENT_BUY_LONG", "ORDER_INTENT_BUY_SHORT"}
    ask = next(o for o in app.orders.values() if o.side == "ask")
    sent = float(by_intent["ORDER_INTENT_BUY_SHORT"]["price"]["value"])
    assert sent == (ask.price if conv == "yes" else round(1 - ask.price, 2))
    for o in venue.orders:
        assert o["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE" and o["postOnly"]
    assert ask.good_till == pytest.approx(clock[0] + app.p.gtd_s)


def test_gtd_rejected_falls_back_to_gtc(checked):
    clock, venue, books, app = checked(convention="yes", gtd_ok=False,
                                       params=LiveParams(require_gtd=False))
    quote_after_checks(clock, books, app)
    assert not app.gtd_on and app.conv == "yes"
    assert venue.orders and all(o["tif"] == "TIME_IN_FORCE_GOOD_TILL_CANCEL"
                                for o in venue.orders)


def test_gtd_rejected_blocks_quoting_when_required(checked):
    clock, venue, books, app = checked(convention="yes", gtd_ok=False)
    quote_after_checks(clock, books, app)
    assert app.gtd_checked and not app.gtd_on and app.conv == "yes"
    assert app.decision.reason == "dead-man not verified"
    assert venue.orders == []


def test_post_only_ignored_stops_the_run(checked):
    clock, venue, books, app = checked(convention="yes", post_only=False)
    quote_after_checks(clock, books, app)
    assert app.stop_request and app.conv == "unverified"
    assert venue.orders == []


def test_quotes_are_refreshed_before_they_expire(checked):
    clock, venue, books, app = checked(convention="yes")
    quote_after_checks(clock, books, app)
    first = {o["id"] for o in venue.orders}
    clock[0] += app.p.gtd_s - app.p.gtd_refresh_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.orders == []
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.orders and first.isdisjoint(o["id"] for o in venue.orders)
    assert app.stats["refreshed"] == 2 and app.stats["fills"] == 0


def test_expired_or_venue_cancelled_order_is_not_a_fill(checked):
    clock, venue, books, app = checked(convention="yes")
    quote_after_checks(clock, books, app)
    clock[0] += app.p.gtd_s + 0.5            # the loop died: the venue expires the quotes
    frame(books, clock)
    run(app, clock)
    assert app.stats["expired"] == 2 and app.stats["fills"] == 0 and not app.q
    for o in list(venue.orders):             # a halt: the venue cancels what rests
        venue._cancel(o["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.stats["venue_canceled"] == 2
    assert app.stats["fills"] == 0 and app.stats["mismatches"] == 0


def test_short_fill_reduces_with_sell_short(checked):
    clock, venue, books, app = checked(convention="yes")
    quote_after_checks(clock, books, app)
    ask = next(o for o in venue.orders if o["intent"] == "ORDER_INTENT_BUY_SHORT")
    venue.fill(ask["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q[SLUG] == -1.0 and app.fills[-1].side == "ask"
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    intents = {o["intent"] for o in venue.orders}
    assert "ORDER_INTENT_SELL_SHORT" in intents       # the bid now buys the short back


def test_good_till_time_format_round_trips():
    t = 1796598300.123
    s = good_till_iso(t)
    assert s == "2026-12-06T23:05:00.123Z"
    assert parse_time(s) == pytest.approx(t)
    assert parse_time("2026-12-06T23:05:00.123456789Z") == pytest.approx(1796598300.123456)


def test_short_check_inconclusive_when_both_legs_reject_or_book_unsuitable(tmp_path, monkeypatch):
    from venues.pm_us.venue_checks import check_short_convention
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    venue = FakeVenue(Guard(caps, "unverified"), clock)

    async def no_shorts(req):
        raise ApiError(403, '{"message":"short intents not enabled"}', "/v1/orders")
    venue.create = no_shorts
    r = asyncio.run(check_short_convention(venue, SLUG, 0.74, 0.75))
    assert r["convention"] == "inconclusive" and [x["result"] for x in r["legs"]] == \
        ["rejected", "rejected"]
    r = asyncio.run(check_short_convention(venue, SLUG, 0.97, 0.98))
    assert r["convention"] == "inconclusive" and "legs" not in r


# ---- E10 kill switch #4, B6 recon cadence, B6 min_requote_ms --------------------------------

def test_rule_change_kill_switch_cancels_pauses_and_approves(env):
    clock, venue, books, app = env
    # Window 1 establishes baseline and quotes normally.
    frame(books, clock, slug=SLUG)
    run(app, clock)
    assert venue.orders and not app.snapshot()["rule_paused"]

    # Window 2 has identical rules (only slug & timestamps change): stays unpaused and quotes.
    slug2 = "cpc-btc-updown-5m-2026-11-29-1018z"
    clock[0] = T0 + 350.0
    venue.market_doc = market(slug=slug2, start=T0 + 300, end=T0 + 600, tick=0.01, fee=0.11)
    frame(books, clock, slug=slug2)
    run(app, clock)
    assert app.window.slug == slug2
    assert not app.rule_monitor.is_paused("btc-5m")
    assert not app.snapshot()["rule_paused"]
    assert venue.orders

    # Window 3 changes tick size and fee while orders rest on Window 2: cancels all & latches.
    slug3 = "cpc-btc-updown-5m-2026-11-29-1023z"
    clock[0] = T0 + 650.0
    venue.market_doc = market(slug=slug3, start=T0 + 600, end=T0 + 900, tick=0.001, fee=0.0695)
    frame(books, clock, slug=slug3)
    run(app, clock)
    assert venue.orders == []
    assert app.stats["rule_changes"] == 1
    assert app.rule_monitor.is_paused("btc-5m")
    assert app.snapshot()["rule_paused"] is True
    assert app.decision.reason.startswith("rule change paused:")
    assert any(ev["kind"] == "rule_change" and ev["slug"] == slug3 for ev in app.recent)

    # Window 4 reverts to original rules, but Kill Switch #4 stays latched until manual approval.
    slug4 = "cpc-btc-updown-5m-2026-11-29-1028z"
    clock[0] = T0 + 950.0
    venue.market_doc = market(slug=slug4, start=T0 + 900, end=T0 + 1200, tick=0.01, fee=0.11)
    frame(books, clock, slug=slug4)
    run(app, clock)
    assert app.rule_monitor.is_paused("btc-5m")
    assert venue.orders == []

    # Manual approval clears the latch and quoting resumes on the next tick.
    rec = app.approve_rule_change(approved_by="operator", note="verified restored rules")
    assert rec.approved_by == "operator"
    assert not app.rule_monitor.is_paused("btc-5m")
    assert app.snapshot()["rule_paused"] is False
    run(app, clock)
    assert venue.orders and app.decision.reason is None


def test_reconcile_cadence_respects_intervals_and_queries_positions_on_fill(env):
    clock, venue, books, app = env
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 1
    assert venue.positions_calls == 1
    assert venue.balances_calls == 1
    assert len(venue.orders) == 1

    # Sub-5s ticks do NOT call open_orders or positions.
    for _ in range(4):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
    assert venue.open_orders_calls == 1
    assert venue.positions_calls == 1
    assert venue.balances_calls == 1

    # At 5s cadence (< 60s), open_orders runs while positions/balances are skipped.
    clock[0] += 1.1
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 2
    assert venue.positions_calls == 1
    assert venue.balances_calls == 1

    # Advancing past 60s triggers the periodic positions & balances reconcile.
    clock[0] += 55.0
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 3
    assert venue.positions_calls == 2
    assert venue.balances_calls == 2

    # If an order disappears (filled) well before the next 60s interval, positions runs immediately.
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 4
    assert venue.positions_calls == 3
    assert venue.balances_calls == 3
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0


def test_min_requote_ms_throttles_placements_without_delaying_cancels(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    params = LiveParams(min_requote_ms=200.0)
    venue, books, app = make_app(tmp_path, clock, params=params)

    # First placement at t=100.00 succeeds immediately.
    frame(books, clock, bid=0.74, ask=0.75)
    run(app, clock)
    assert len(venue.orders) == 1
    assert app.stats["placed"] == 1 and app.stats["canceled"] == 0

    # 50 ms later (< 200 ms cooldown), book & fair jump: cancel is IMMEDIATE, new place deferred.
    clock[0] += 0.05
    app.feed.level = K * (1 + 5e-4)
    venue.bid, venue.ask = 0.80, 0.81
    frame(books, clock, bid=0.80, ask=0.81)
    run(app, clock)
    assert venue.orders == []
    assert app.stats["canceled"] == 1
    assert app.stats["placed"] == 1

    # 50 ms later (still < 200 ms cooldown): B1 reconciles the cancel, cooldown still defers place.
    clock[0] += 0.05
    frame(books, clock, bid=0.80, ask=0.81)
    run(app, clock)
    assert venue.orders == []
    assert app.stats["placed"] == 1
    assert app.stats["throttled"] >= 1

    # Once 200 ms have elapsed since the prior placement, the new quote places cleanly.
    clock[0] += 0.15
    frame(books, clock, bid=0.80, ask=0.81)
    run(app, clock)
    assert len(venue.orders) == 1
    assert app.stats["placed"] == 2

    # A spot-shock cancel 10 ms after placement is NEVER delayed by min_requote_ms.
    clock[0] += 0.01
    app.feed.move_bp = lambda now, w: 50.0
    frame(books, clock, bid=0.80, ask=0.81)
    run(app, clock)
    assert venue.orders == [] and app.decision.shock is True


# ---- kill switches, breakers and blackouts (items 1 to 9) ---------------------------------------

def _switch_state(app, name):
    return next(x for x in app.snapshot()["kill_switches"] if x["name"] == name)


def _crossing(req):
    raise ApiError(400, '{"message":"order would cross (participateDontInitiate)"}',
                   "/v1/orders")


def test_postonly_crosses_are_counted_apart_and_trip_only_their_own_breaker(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    venue.create = _crossing
    for _ in range(12):
        asyncio.run(app._place(app.window, Want("bid", 0.5, 1.0), 0.5))
    assert app.stats["postonly_rejected"] == 12 and app.stats["rejected"] == 0
    reason = app.risk.paused(clock[0])
    assert reason is not None and reason.startswith("post-only rejects")
    assert app.snapshot()["stats"]["postonly_rejected"] == 12


def test_genuine_errors_still_trip_the_reject_breaker(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)

    async def boom(req):
        raise ApiError(500, '{"message":"internal"}', "/v1/orders")
    venue.create = boom
    for _ in range(10):
        asyncio.run(app._place(app.window, Want("bid", 0.5, 1.0), 0.5))
    assert app.stats["rejected"] == 10 and app.stats["postonly_rejected"] == 0
    assert (app.risk.paused(clock[0]) or "").startswith("reject rate")


def test_exit_is_held_when_the_book_trails_the_fair_input(env):
    clock, venue, books, app = env
    frame(books, clock, bid=0.62, ask=0.64)
    book = books.get(SLUG)
    own = {"bid": {}, "ask": {}}
    fresh = app._exit(4.0, 0.60, 0.02, book, own, clock[0])
    assert fresh is not None and fresh.side == "ask"
    clock[0] += 0.8                              # the spot moved on; the book did not
    assert app._exit(4.0, 0.60, 0.02, book, own, clock[0]) is None
    assert app._exit_hold and "behind the fair input" in app._exit_hold


def test_a_resting_bid_is_pulled_when_the_limits_tighten(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert len(venue.orders) == 1
    app.risk.p = replace(app.p, d_max_usd_per_bp=1e-9)   # any exposure now breaches
    run(app, clock)
    assert venue.orders == [] and "delta dollars" in (app.decision.reason or "")


def test_nowcast_residual_kill_switch_cancels_and_clears(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    app.feed.last_resid_bp = lambda n: [0.1, 2.5, 0.1]
    run(app, clock)
    assert venue.orders == [] and "k3_nowcast" in (app.decision.halt or "")
    k3 = _switch_state(app, "k3_nowcast")
    assert k3["state"] == "tripped" and k3["tripped"] and "2.50 bp" in k3["detail"]
    assert app.stats["kill_trips"] >= 1
    app.feed.last_resid_bp = lambda n: [0.1, -0.1, 0.1]
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("k3_nowcast") and venue.orders


def _acks(app, ms, times):
    for t in times:
        app.ack_ms.append(ms)
        app.ack_t.append(t)


def test_ack_latency_widens_then_cancels_and_recovers(env):
    clock, venue, books, app = env
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    now = clock[0]
    app.ack_ms.clear()
    app.ack_t.clear()
    _acks(app, 20.0, [now - 120 - i for i in range(20)])        # baseline, 2 to 10 min old
    _acks(app, 70.0, [now - 5 - i for i in range(5)])           # this minute at 3.5x
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k7_ack_widen") and not app.switches.active("k7_ack_cancel")
    snap = app.snapshot()
    assert snap["widen"] == app.p.ack_widen_factor
    assert snap["ack_ratio"] == pytest.approx(3.5, rel=1e-3)
    assert venue.orders                                          # widened, not cancelled

    app.ack_ms.clear()
    app.ack_t.clear()
    _acks(app, 20.0, [now - 120 - i for i in range(20)])
    _acks(app, 120.0, [now - 5 - i for i in range(5)])          # 6x: cancel all
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k7_ack_cancel") and venue.orders == []
    assert "k7_ack_cancel" in (app.decision.halt or "")

    app.ack_ms.clear()
    app.ack_t.clear()
    _acks(app, 20.0, [now - 120 - i for i in range(20)])
    _acks(app, 22.0, [now - 5 - i for i in range(5)])           # back to baseline
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("k7_ack_cancel") and not app.switches.active("k7_ack_widen")
    assert venue.orders


def test_headroom_cancel_needs_its_dwell_and_clears_with_hysteresis(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    venue.rate_headroom = lambda: 0.0           # just after a 429
    for _ in range(3):                          # 1.5 s below 5%: not yet
        clock[0] += 0.5
        frame(books, clock)
        run(app, clock)
    assert not app.switches.active("k8_cancel") and venue.orders
    clock[0] += 4.0                             # 5.5 s below: cancel all
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k8_cancel") and venue.orders == []
    venue.rate_headroom = lambda: 0.07          # above 5%, under the 10% clear level
    clock[0] += 0.5
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k8_cancel")
    venue.rate_headroom = lambda: 0.12
    clock[0] += 0.5
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("k8_cancel") and venue.orders


def test_throttle_level_trips_only_after_its_longer_dwell(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    venue.rate_headroom = lambda: 0.15
    for _ in range(29):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
    assert not app.switches.active("k8_throttle")
    for _ in range(3):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
    assert app.switches.active("k8_throttle") and app.snapshot()["throttle"] is True
    assert not app.switches.active("k8_cancel") and app.decision.halt is None


def test_position_mismatch_freezes_until_a_manual_reset(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    venue.pos = 1.0                              # a fill this run never saw
    clock[0] += app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k9_reconciliation") and venue.orders == []
    frozen = app.snapshot()["recon_frozen"]
    assert isinstance(frozen, dict) and "position mismatch" in frozen["reason"]
    assert app.q[SLUG] == 1.0 and app.stats["mismatches"] == 1      # the venue position is kept
    clock[0] += 10.0
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k9_reconciliation") and venue.orders == []   # no auto-resume
    app.reset_recon_freeze(approved_by="test", note="checked venue")
    assert app.snapshot()["recon_frozen"] is False
    with pytest.raises(ValueError, match="no reconciliation freeze"):
        app.reset_recon_freeze()


def test_an_untracked_venue_order_freezes_and_is_swept(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    venue.orders.append({"id": "stray", "marketSlug": SLUG, "intent": "ORDER_INTENT_BUY_LONG",
                         "price": {"value": "0.30", "currency": "USD"}, "quantity": 1.0,
                         "leavesQuantity": 1.0, "postOnly": True,
                         "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL", "gtt": None})
    venue.docs["stray"] = {"id": "stray", "state": "ORDER_STATE_NEW", "cumQuantity": "0"}
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k9_reconciliation")
    assert "did not place" in app.snapshot()["recon_frozen"]["reason"]
    assert venue.orders == []                    # the sweep took the stray too


def test_a_balance_posting_lag_is_pending_then_explained(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    venue.lag_cash = True
    venue.fill(venue.orders[0]["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.fills and app.cashm.pending and not app.switches.active("k11_balance")
    venue.post_cash()
    clock[0] += 5.1
    frame(books, clock)
    run(app, clock)
    assert not app.cashm.pending and app.cashm.last.status == "explained"
    assert not app.switches.active("k11_balance")


def test_an_unexplained_balance_change_halts_until_a_manual_reset(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    venue.cash -= 5.0                            # a withdrawal nobody made here
    clock[0] += app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k11_balance") and venue.orders == []
    assert app.snapshot()["cash_diff"] == pytest.approx(-5.0)
    app.reset_balance_halt(approved_by="test")
    frame(books, clock)
    run(app, clock)                              # the next read re-anchors on the balance
    assert not app.switches.active("k11_balance") and venue.orders


def test_clock_offset_halts_quoting_until_back_within_limit(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    app.clock_probe = lambda: (6.2, 0.1)
    asyncio.run(app.clock_check(clock[0]))
    frame(books, clock)
    run(app, clock)
    assert venue.orders == [] and "k12_clock" in (app.decision.halt or "")
    k12 = _switch_state(app, "k12_clock")
    assert k12["state"] == "tripped" and k12["tripped"] and "6.20 ms" in k12["detail"]
    app.clock_probe = lambda: (1.0, 0.1)
    asyncio.run(app.clock_check(clock[0]))
    frame(books, clock)
    run(app, clock)
    assert venue.orders and not app.switches.active("k12_clock")


def test_clock_probe_runs_off_the_loop_and_failures_keep_the_last_reading(env):
    clock, venue, books, app = env
    seen = []

    def probe():
        seen.append(threading.get_ident())
        return (0.5, 0.1)
    app.clock_probe = probe
    asyncio.run(app.clock_check(clock[0]))
    assert seen and seen[0] != threading.get_ident()
    app.clock_probe = lambda: None
    before = app.stats["clock_failed"]
    asyncio.run(app.clock_check(clock[0]))
    assert app.stats["clock_failed"] == before + 1 and app.clock_offset_ms == 0.5


def test_clock_checks_run_on_their_own_cadence(env):
    clock, venue, books, app = env
    calls = []

    def probe():
        calls.append(1)
        return (0.0, 0.1)
    app.clock_probe = probe

    async def go():
        app._clock_schedule(clock[0])            # not due: the last check was at the start
        assert app._clock_task is None
        clock[0] += app.p.clock_check_s
        app._clock_schedule(clock[0])
        await app._clock_task
    asyncio.run(go())
    assert len(calls) == 1


def test_a_macro_release_halts_and_cancels_inside_its_blackout(tmp_path, monkeypatch):
    clock = [T0 + 50]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    event = datetime.fromtimestamp(T0 + 200, ZoneInfo("America/New_York")).isoformat()
    venue, books, app = make_app(tmp_path, clock, params=LiveParams(macro_events=(event,)))
    frame(books, clock)
    run(app, clock)
    assert venue.orders                          # the blackout starts 120 s before T0+200
    clock[0] = T0 + 100
    frame(books, clock)
    run(app, clock)
    assert venue.orders == [] and "calendar_macro" in (app.decision.halt or "")
    bl = app.snapshot()["blackouts"]["calendar_macro"]
    assert bl["state"] == "tripped" and "macro release" in bl["reason"]


def test_maintenance_halts_from_ten_minutes_before_it_starts(env):
    clock, venue, books, app = env
    local = datetime.fromtimestamp(clock[0], ZoneInfo("America/New_York"))
    start = local.replace(second=0, microsecond=0) + timedelta(minutes=1)
    end = start + timedelta(minutes=1)
    app.schedule = calendar.Schedule.from_params(replace(
        app.p, maintenance_weekday=local.weekday(), maintenance_start=start.strftime("%H:%M"),
        maintenance_end=end.strftime("%H:%M")))
    frame(books, clock)
    run(app, clock)
    assert venue.orders == [] and "calendar_maintenance" in (app.decision.halt or "")


def test_a_missing_next_window_pauses_the_product_near_the_end(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    venue.unlisted.add(slug_for("btc", "5m", T0 + 400))   # the window after this one
    clock[0] = T0 + 250                                    # 50 s before the end
    frame(books, clock)
    run(app, clock)
    assert venue.orders == [] and "calendar_next_window" in (app.decision.halt or "")
    venue.unlisted.clear()
    venue.market_doc = market(slug=slug_for("btc", "5m", T0 + 400), start=T0 + 300,
                              end=T0 + 600)
    clock[0] = T0 + 255
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("calendar_next_window")


def test_approval_refuses_a_regime_the_operator_did_not_see(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    with pytest.raises(ValueError, match="expected regime"):
        app.approve_rule_change("op", market=venue.market_doc, expected_regime_id="nope")
    rid = snapshot_regime_id(extract_rule_snapshot(venue.market_doc, venue="us"))
    rec = app.approve_rule_change("op", market=venue.market_doc, expected_regime_id=rid)
    assert rec.new_regime_id == rid


def test_rule_change_view_carries_the_baseline_and_the_live_regime(env):
    clock, venue, books, app = env
    frame(books, clock, slug=SLUG)
    run(app, clock)
    slug3 = "cpc-btc-updown-5m-2026-11-29-1023z"
    clock[0] = T0 + 650.0
    venue.market_doc = market(slug=slug3, start=T0 + 600, end=T0 + 900, tick=0.001, fee=0.0695)
    frame(books, clock, slug=slug3)
    run(app, clock)
    rc = app.snapshot()["rule_change"]
    assert rc is not None and rc["diff"]
    assert rc["baseline_regime_id"] and rc["live_regime_id"] == rc["latest_regime_id"]
    assert rc["live_regime_id"] != rc["baseline_regime_id"]


def test_snapshot_shapes_for_the_dashboard(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    snap = app.snapshot()
    names = {x["name"] for x in snap["kill_switches"]}
    assert {"k3_nowcast", "k7_ack_cancel", "k8_cancel", "k9_reconciliation",
            "k11_balance", "k12_clock"} <= names
    assert all({"name", "state", "detail", "tripped"} <= x.keys() for x in snap["kill_switches"])
    assert snap["recon_frozen"] is False and snap["rule_change"] is None
    assert set(snap["blackouts"]) == {"calendar_maintenance", "calendar_macro",
                                      "calendar_next_window"}
    assert isinstance(snap["breakers"], list)
    json.dumps(snap, default=str)


# ---- M3..M14, P3, P5 audit features --------------------------------------------------------

def test_late_window_s_controls_spot_staleness_and_no_quote_reason(tmp_path, monkeypatch):
    clock = [T0 + 210.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    params = LiveParams(late_window_s=60.0, next_window_lead_s=30.0, c0=0.05,
                        spot_stale_s=0.5, spot_stale_late_s=0.2)
    venue, books, app = make_app(tmp_path, clock, params=params)
    app.feed.level = K
    spot_limits: list[float] = []
    spot_age = [0.0]

    def staleness(now, idx_max, spot_max):
        spot_limits.append(spot_max)
        return f"spot {spot_age[0]:.1f}s stale" if spot_age[0] > spot_max else None

    app.feed.staleness = staleness
    app.feed.last_resid_bp = lambda n: [1.5, 0.1, 0.1]   # nowcast_ok=False, < kill_nowcast_bp
    frame(books, clock, bid=0.70, ask=0.72)
    run(app, clock)
    assert spot_limits[-1] == pytest.approx(0.5)
    assert app.decision.reason is None and venue.orders

    # Inside late_window_s=60s: nowcast_ok=False triggers no_quote_reason and spot_stale_late_s.
    clock[0] = T0 + 250.0                                # 50s left < 60s
    frame(books, clock, bid=0.70, ask=0.72)
    run(app, clock)
    assert spot_limits[-1] == pytest.approx(0.2)
    assert app.decision.reason == "nowcast off near 50c, last 60 s"
    assert venue.orders == []

    # Spot age 0.3s is fine outside late_window_s (0.5s) and stale inside it (0.2s).
    spot_age[0] = 0.3
    app.feed.last_resid_bp = lambda n: [0.1, -0.1, 0.1]
    frame(books, clock, bid=0.70, ask=0.72)
    run(app, clock)
    assert app.decision.reason == "spot 0.3s stale" and app.switches.active("k1_feed")


def test_fee_coefficient_logged_on_window_event_and_window_row(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    venue.market_doc = market(fee=0.0695)
    frame(books, clock)
    run(app, clock)
    win_ev = next(e for e in app.recent if e["kind"] == "window")
    assert win_ev["fee_coefficient"] == pytest.approx(0.0695)
    clock[0] = T0 + 330.0
    venue.market_doc = market(resolved_up=True, fee=0.0695)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    assert app._windows_out[-1]["fee_coefficient"] == pytest.approx(0.0695)


def test_reset_reject_latch_clears_latch_logs_and_raises_when_unlatched(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    params = LiveParams(reject_min_orders=2, reject_pause_s=10.0, reject_latch_n=3,
                        reject_latch_window_s=3600.0)
    venue, books, app = make_app(tmp_path, clock, params=params)
    with pytest.raises(ValueError, match="no reject latch"):
        app.reset_reject_latch()

    frame(books, clock)
    run(app, clock)
    real_create = venue.create

    async def boom(req):
        raise ApiError(500, '{"message":"internal"}', "/v1/orders")

    venue.create = boom
    for _ in range(3):
        for _ in range(2):
            asyncio.run(app._place(app.window, Want("bid", 0.5, 1.0), 0.5))
        clock[0] += app.p.reject_pause_s + 1.0
    assert app.risk.reject_latched

    clock[0] += 20.0
    frame(books, clock)
    run(app, clock)
    assert "reject latch" in (app.decision.reason or "") and venue.orders == []

    app.reset_reject_latch(approved_by="op", note="venue healthy")
    assert not app.risk.reject_latched
    assert any(
        e.get("kind") == "kill_switch" and e.get("name") == "k6_reject"
        and e.get("state") == "released" and e.get("approved_by") == "op"
        and e.get("note") == "venue healthy"
        for e in app.recent
    )
    with pytest.raises(ValueError, match="no reject latch"):
        app.reset_reject_latch()

    venue.create = real_create
    clock[0] += app.p.reject_pause_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert venue.orders


def test_cancel_acks_feed_ack_series_and_ack_ratio_uses_ack_quantile(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    n_before = len(app.ack_ms)
    clock[0] += 0.25
    asyncio.run(app._cancel(oid, "test"))
    assert len(app.ack_ms) == n_before + 1
    assert len(app.ack_t) == n_before + 1
    assert app.ack_t[-1] == clock[0]
    assert len(app.cancel_ms) >= 1

    now = clock[0]
    app.ack_ms.clear()
    app.ack_t.clear()
    _acks(app, 20.0, [now - 120 - i for i in range(20)])
    for i, ms in enumerate([20.0] * 9 + [120.0]):
        app.ack_ms.append(ms)
        app.ack_t.append(now - 5 - i)

    app.p = replace(app.p, ack_quantile=0.5)
    ratio50, cur50, base50 = app._ack_ratio(now)
    assert (ratio50, cur50, base50) == pytest.approx((1.0, 20.0, 20.0))

    app.p = replace(app.p, ack_quantile=0.95)
    ratio95, cur95, base95 = app._ack_ratio(now)
    assert cur95 == pytest.approx(kpi.pctl([20.0] * 9 + [120.0], 0.95))
    assert base95 == pytest.approx(20.0)
    assert ratio95 == pytest.approx(cur95 / 20.0)
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k7_ack_widen")


def test_ack_series_uses_wire_time_not_limiter_wait(env):
    """Kill switch 7 judges the venue: a call that waited in our rate limiter records only the
    wire time the client reported (Dec 7 live: 253 ms p95 timed, ~68 ms on the wire)."""
    from venues.pm_us.client import WIRE_MS

    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    real_cancel = venue.cancel

    async def slow_cancel(o, slug):
        await asyncio.sleep(0.05)      # our limiter wait
        WIRE_MS.set(3.0)               # what the venue took
        await real_cancel(o, slug)

    venue.cancel = slow_cancel
    asyncio.run(app._cancel(oid, "test"))
    assert app.ack_ms[-1] == pytest.approx(3.0)
    assert app.cancel_ms[-1] == pytest.approx(3.0)


def test_private_down_uses_fast_reconcile_cadence(env):
    clock, venue, books, app = env

    class FakePrivate:
        def __init__(self):
            self.live = True

    priv = FakePrivate()
    app.private = priv
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 1

    # While private.live is True, 1.1 s (< reconcile_orders_s=5.0) does not reconcile.
    clock[0] += 1.1
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 1

    # Once private.live is False, private_down_reconcile_s (1.0 s) applies immediately.
    priv.live = False
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 2

    clock[0] += 0.5
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 2

    clock[0] += 0.6
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 3

    priv.live = True
    clock[0] += 1.5
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 3

    clock[0] += 3.6
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == 4


def test_on_private_frame_parses_nested_shapes_and_ignores_garbage(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    app._force_reconcile = False

    # Malformed JSON, non-object JSON, and untracked orders are safely ignored.
    app.on_private_frame(clock[0], "{not json")
    app.on_private_frame(clock[0], "123")
    app.on_private_frame(clock[0], json.dumps({"order": {"id": "other", "cumQuantity": "1"}}))
    assert app._force_reconcile is False and app._priv_seen == {}

    app.on_private_frame(clock[0] + 0.1, json.dumps(
        {"data": {"order": {"id": oid, "cumQuantity": "0.5"}}}))
    assert app._force_reconcile is True
    assert app._priv_seen[oid][-1] == (clock[0] + 0.1, 0.5)

    app._force_reconcile = False
    app.on_private_frame(clock[0] + 0.2, json.dumps(
        {"events": [{"orderId": oid, "cum_quantity": "0.75"}]}))
    assert app._force_reconcile is True
    assert app._priv_seen[oid][-1] == (clock[0] + 0.2, 0.75)

    app._force_reconcile = False
    t_fill = clock[0] + 0.3
    app.on_private_frame(t_fill, json.dumps({"payload": {"order_id": oid, "cumQuantity": 1.0}}))
    assert app._force_reconcile is True
    assert app._priv_seen[oid][-1] == (t_fill, 1.0)

    # _force_reconcile runs reconcile on the very next tick and uses the private timestamp.
    venue.fill(oid)
    clock[0] = t_fill + 0.05
    frame(books, clock)
    run(app, clock)
    assert app.fills[-1].t_src == "private" and app.fills[-1].t == pytest.approx(t_fill)


def test_taker_fee_delta_and_bust_reversals(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, "unverified")
    venue = FakeVenue(guard, clock)
    books = VenueBooks()
    ledger = Ledger(tmp_path / "ledger")
    app = LiveApp(venue, guard, LiveParams(require_gtd=False), "unverified",
                  EventLog(tmp_path / "ev"), FakeFeed(clock), books, FakeStream(),
                  clock_probe=lambda: (0.0, 0.1), ledger=ledger)
    app.gtd_checked = app.conv_checked = True

    async def sleep(dt):
        clock[0] += dt

    app._sleep = sleep
    asyncio.run(app.clock_check(clock[0]))
    venue.market_doc = market(fee=0.0695)   # the window's theta: the M12 numbers below use it
    frame(books, clock)
    run(app, clock)
    app.cashm.check(clock[0], venue.cash, 0.0)

    # M12: cumulative order-level rounding across partial exit fills (0.017375 * q at px=0.50).
    o = Order("ex1", SLUG, "ask", 0.50, 2.0, 2.0, clock[0], 0.50,
              exit=True, intent="ORDER_INTENT_SELL_LONG")
    d1 = app._taker_fee_delta(o, 0.0, 1.0)
    d2 = app._taker_fee_delta(o, 1.0, 2.0)
    assert d1 == Decimal("0.02") and d2 == Decimal("0.01")
    assert d1 + d2 == us_taker_fee(f"{app.p.api_taker_theta}", "2", "0.50")

    app._on_fill(o, 1.0, clock[0])
    o.leaves = 1.0
    app._on_fill(o, 1.0, clock[0])
    o.leaves = 0.0
    rebate_rate = Decimal(f"{app.p.taker_rebate}")
    assert app.cashm.fee_slack == pytest.approx(0.03 * app.p.taker_rebate)
    assert app._ledger_rebates == Decimal("0.03") * rebate_rate

    # M11: busting reverses cash, net taker fee, cashm.fee_slack, and _ledger_rebates.
    app._on_bust(o, 1.0, clock[0])
    o.leaves = 1.0
    assert app.cashm.fee_slack == pytest.approx(0.02 * app.p.taker_rebate)
    assert app._ledger_rebates == Decimal("0.02") * rebate_rate

    app._on_bust(o, 1.0, clock[0])
    o.leaves = 2.0
    assert app.cashm.fee_slack == pytest.approx(0.0)
    assert app._ledger_rebates == Decimal("0")
    assert app.cashm.expected(0.0) == pytest.approx(venue.cash)
    assert app.switches.active("k10_fill_busted")

    # Whole-fill bust also writes a bust row to the ledger.
    o2 = Order("ex2", SLUG, "ask", 0.50, 2.0, 2.0, clock[0], 0.50,
               exit=True, intent="ORDER_INTENT_SELL_LONG")
    app._on_fill(o2, 2.0, clock[0])
    o2.leaves = 0.0
    app._on_bust(o2, 2.0, clock[0])
    assert any(r["type"] == "bust" and r["venue_fill_id"] == "ex2:2" for r in ledger.rows())
    assert app.cashm.fee_slack == pytest.approx(0.0)
    assert app._ledger_rebates == Decimal("0")


def test_kpis_and_window_row_filter_ghost_and_estimated_fills(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)

    f_priv = Fill(clock[0], SLUG, "bid", 0.40, 1.0, 0.41, fid="o1:1", t_src="private",
                  marks={"1": 2.0, "5": 4.0, "30": 6.0, "60": 8.0}, cash=-0.40)
    f_est = Fill(clock[0], SLUG, "bid", 0.50, 2.0, 0.51, fid="o2:2", t_src="estimated",
                 marks={"1": -50.0, "5": -40.0, "30": 3.0, "60": 5.0}, cash=-1.00)
    f_ghost = Fill(clock[0], SLUG, "bid", 0.90, 5.0, 0.91, fid="ghost:s:1", t_src="ghost",
                   marks={"1": -90.0, "5": -80.0, "30": -70.0, "60": -60.0}, cash=-4.50)
    app.window_fills[SLUG] = [f_priv, f_est, f_ghost]
    app._all_fills = [f_priv, f_est, f_ghost]
    app._win_time[SLUG]["quoting"] = 60.0
    app._quote_s = 60.0

    clock[0] = T0 + 330.0
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))

    wrow = app._windows_out[-1]
    assert wrow["markout_c"]["1"] == pytest.approx(2.0)
    assert wrow["markout_c"]["5"] == pytest.approx(4.0)
    assert wrow["markout_c"]["30"] == pytest.approx((1.0 * 6.0 + 2.0 * 3.0) / 3.0)
    assert wrow["markout_c"]["60"] == pytest.approx((1.0 * 8.0 + 2.0 * 5.0) / 3.0)
    assert wrow["markout_c"]["settle"] == pytest.approx((1.0 * 60.0 + 2.0 * 50.0) / 3.0)

    k = app._kpis(clock[0])
    assert k["n_fills"] == 2
    assert k["contracts"] == pytest.approx(3.0)
    assert k["fill_rate"]["per_quote_minute"] == pytest.approx(2.0)
    assert k["net_c_per_contract"] == pytest.approx(100.0 * (0.60 + 1.00) / 3.0)


def test_ab_arm_switches_by_window_parity_and_logs_ab_arm(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    params = LiveParams(gtd_s=10.0, gtd_refresh_s=3.0,
                        ab=(("gtd_s", 30.0), ("gtd_refresh_s", 5.0)))
    assert params.arm(T0)[0] == "A" and params.arm(T0 + 300)[0] == "B"

    venue, books, app = make_app(tmp_path, clock, params=params)
    frame(books, clock, slug=SLUG)
    run(app, clock)
    assert app._arm == "A" and app.p.gtd_s == 10.0 and app.p.gtd_refresh_s == 3.0
    assert any(e["kind"] == "window" and e["slug"] == SLUG and e["ab_arm"] == "A"
               for e in app.recent)

    slug2 = slug_for("btc", "5m", T0 + 300)
    clock[0] = T0 + 350.0
    venue.market_doc = market(slug=slug2, start=T0 + 300, end=T0 + 600)
    frame(books, clock, slug=slug2)
    run(app, clock)
    assert app._arm == "B" and app.p.gtd_s == 30.0 and app.p.gtd_refresh_s == 5.0
    assert app.risk.p is app.p and app.tox.p is app.p
    assert any(e["kind"] == "window" and e["slug"] == slug2 and e["ab_arm"] == "B"
               for e in app.recent)

    slug3 = slug_for("btc", "5m", T0 + 600)
    clock[0] = T0 + 650.0
    venue.market_doc = market(slug=slug3, start=T0 + 600, end=T0 + 900)
    frame(books, clock, slug=slug3)
    run(app, clock)
    assert app._arm == "A" and app.p.gtd_s == 10.0 and app.p.gtd_refresh_s == 3.0
    assert any(e["kind"] == "window" and e["slug"] == slug3 and e["ab_arm"] == "A"
               for e in app.recent)


def test_toxicity_pull_observes_in_tick_and_blocks_quoting(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    params = LiveParams(toxicity_pull=True, toxicity_min_obs=10, toxicity_pull_pctile=0.9)
    venue, books, app = make_app(tmp_path, clock, params=params)
    move = [0.5]
    app.feed.spot_move_bp = lambda t, w: move[0]

    for _ in range(10):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
    assert len(app.tox._moves) == 10
    assert app.decision.reason is None and venue.orders

    move[0] = 5.0
    clock[0] += 1.0
    frame(books, clock)
    run(app, clock)
    assert (app.decision.reason or "").startswith("toxicity pull")
    assert venue.orders == []

    move[0] = 0.5
    clock[0] += 1.0
    frame(books, clock)
    run(app, clock)
    assert app.decision.reason is None and venue.orders



# ---- forced reconciles are spaced (Dec 7 live run 2: 7-9 requests per quote cycle) -------------
def _spaced(tmp_path, monkeypatch, gap=1.0):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock,
                                 params=LiveParams(force_reconcile_min_s=gap))
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)                     # first tick: reconcile and a quote
    assert len(venue.orders) == 1
    return clock, venue, books, app


def test_routine_forced_reconcile_waits_for_the_gap_and_skips_positions(tmp_path, monkeypatch):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    oid = venue.orders[0]["id"]
    oo, pos = venue.open_orders_calls, venue.positions_calls
    # a NEW ack (no fill, not terminal) asks for no read at all (W4-3, 2026-12-08)
    app.on_private_frame(clock[0], json.dumps({"order": {"id": oid, "state": "ORDER_STATE_NEW",
                                                         "cumQuantity": "0"}}))
    assert not app._force_reconcile and not app._urgent_reconcile
    # a terminal frame with no fill is routine: a read, but only at the gap
    app.on_private_frame(clock[0], json.dumps({"order": {"id": oid, "state": "ORDER_STATE_CANCELED",
                                                         "cumQuantity": "0"}}))
    assert app._force_reconcile and not app._urgent_reconcile
    clock[0] += 0.3
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == oo          # inside the 1 s gap: no read
    clock[0] += 0.8
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == oo + 1      # gap passed: one read of open orders
    assert venue.positions_calls == pos           # positions stay on their own cadence


def test_private_fill_frame_reconciles_at_once_with_positions(tmp_path, monkeypatch):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    oid = venue.orders[0]["id"]
    oo, pos = venue.open_orders_calls, venue.positions_calls
    venue.fill(oid)
    t_fill = clock[0] + 0.05
    app.on_private_frame(t_fill, json.dumps({"order": {"id": oid, "cumQuantity": "1"}}))
    assert app._urgent_reconcile
    clock[0] = t_fill + 0.05                      # well inside the gap
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == oo + 1 and venue.positions_calls == pos + 1
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0
    assert app.fills[-1].t_src == "private" and app.fills[-1].t == pytest.approx(t_fill)
    assert not app._urgent_reconcile


def test_failed_cancel_reconciles_at_once(tmp_path, monkeypatch):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    oid = venue.orders[0]["id"]

    async def broken_cancel(o, slug):
        raise ApiError(404, "order not found", "/v1/order/cancel")
    venue.cancel = broken_cancel
    asyncio.run(app._cancel(oid, "test"))
    assert app._urgent_reconcile
    oo = venue.open_orders_calls
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == oo + 1


# ---- a cancel ack costs no lookup or positions read when the venue explains it (Dec 8 run
# 20261208T045750Z-77893: 294 lookups and 206 positions reads for 197 creates starved creates of
# rate tokens; limiter wait p50 182 ms against a 63 ms wire ack) --------------------------------
def _cancel_then_reconcile(tmp_path, monkeypatch, private=None, lookup=True, wait=1.1):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    oid = venue.orders[0]["id"]
    if not lookup:
        venue.docs.pop(oid)                       # the lookup 404s right after a cancel (Dec 7)
    asyncio.run(app._cancel(oid, "requote"))
    if private is not None:
        app.on_private_frame(clock[0] + 0.006, json.dumps({"order": {"id": oid, **private}}))
    calls = (venue.order_calls, venue.positions_calls)
    clock[0] += wait                              # past the forced-reconcile gap
    frame(books, clock)
    run(app, clock)
    return app, venue, oid, (venue.order_calls - calls[0], venue.positions_calls - calls[1])


def test_cancel_ack_with_terminal_private_frame_needs_no_lookup_or_positions(tmp_path,
                                                                            monkeypatch):
    app, venue, oid, (lookups, pos) = _cancel_then_reconcile(
        tmp_path, monkeypatch, private={"state": "ORDER_STATE_CANCELED", "cumQuantity": "0"})
    assert (lookups, pos) == (0, 0)
    assert oid not in app.orders and oid in app.cancelled
    assert app.stats["fills"] == 0 and app.q.get(SLUG, 0.0) == 0.0


def test_cancel_ack_with_lookup_and_no_fill_skips_positions(tmp_path, monkeypatch):
    app, venue, oid, (lookups, pos) = _cancel_then_reconcile(tmp_path, monkeypatch)
    assert (lookups, pos) == (1, 0)               # the order record explains the drop
    assert oid not in app.orders and app.stats["fills"] == 0


def test_cancel_ack_with_nothing_known_still_reads_positions(tmp_path, monkeypatch):
    # a 404 and no private frame: positions are the only check against a fill that raced the
    # cancel, so they are read. Past the young period the order is dropped (W5-1, 2026-12-08)
    app, venue, oid, (lookups, pos) = _cancel_then_reconcile(
        tmp_path, monkeypatch, lookup=False, wait=YOUNG_ORDER_S + 0.1)
    assert lookups == 1 and pos == 1
    assert oid not in app.orders and app.stats["fills"] == 0


def test_cancel_ack_young_with_nothing_known_stays_tracked_until_the_young_period(tmp_path,
                                                                                 monkeypatch):
    # W5-1: no cumQuantity from any source is never a booking; the order is kept while young
    app, venue, oid, (lookups, pos) = _cancel_then_reconcile(tmp_path, monkeypatch, lookup=False)
    assert lookups == 1 and pos == 1
    assert oid in app.orders and app.orders[oid].absent and app.stats["fills"] == 0
    assert app.switches.active("k9_reconciliation") is False and app.stats["mismatches"] == 0


def test_non_terminal_private_frame_is_not_proof_of_no_fill(tmp_path, monkeypatch):
    # an earlier NEW frame's cumQuantity 0 is a guess, not the record: positions are read
    app, venue, oid, (lookups, pos) = _cancel_then_reconcile(
        tmp_path, monkeypatch, private={"state": "ORDER_STATE_NEW", "cumQuantity": "0"},
        lookup=False)
    assert lookups == 1 and pos == 1


def test_terminal_private_frame_with_a_raced_fill_books_it_and_reads_positions(tmp_path,
                                                                              monkeypatch):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    oid = venue.orders[0]["id"]
    venue.fill(oid)                               # the fill lands before the cancel
    asyncio.run(app._cancel(oid, "requote"))
    app.on_private_frame(clock[0] + 0.006, json.dumps(
        {"order": {"id": oid, "state": "ORDER_STATE_FILLED", "cumQuantity": "1"}}))
    calls = (venue.order_calls, venue.positions_calls)
    clock[0] = clock[0] + 0.05                    # a fill frame reconciles at once
    frame(books, clock)
    run(app, clock)
    assert venue.order_calls == calls[0]          # the frame is the record: no lookup
    assert venue.positions_calls == calls[1] + 1
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0


def test_urgent_flag_survives_a_failed_reconcile(tmp_path, monkeypatch):
    clock, venue, books, app = _spaced(tmp_path, monkeypatch)
    app._urgent_reconcile = True

    async def down(slugs):
        raise ApiError(429, "Error 1015: You are being rate limited", "/v1/orders/open")
    real = venue.open_orders
    venue.open_orders = down
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert app._urgent_reconcile                  # still owed
    venue.open_orders = real
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert not app._urgent_reconcile


def test_live_config_spaces_forced_reconciles_and_caps_requests():
    import tomllib
    cfg = tomllib.loads((Path(__file__).parents[2] / "config" / "live_us.toml").read_text())
    assert LiveParams.from_config(cfg).force_reconcile_min_s >= 1.0
    assert cfg["us"]["requests_per_second"] <= 5.0


# ---- cancel-all lists a just-filled order (Dec 7 live run 3, order E6831VF055PA) ----
def _run3(tmp_path, monkeypatch, frame_before_reconcile=True):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, params=LiveParams(force_reconcile_min_s=1.0))
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)                          # filled at the venue ...
    real_cancel_all = venue.cancel_all

    async def lists_the_filled_order(slugs=None):
        await real_cancel_all(slugs)
        return [oid]                         # ... yet the cancel-all reply lists it
    venue.cancel_all = lists_the_filled_order

    async def lookup_404(o):
        raise ApiError(404, '{"message":"not found"}', f"/v1/order/{o}")
    venue.order = lookup_404                 # and the lookup 404s right after the cancel
    t_fill = clock[0] + 0.01
    asyncio.run(app._cancel_all(SLUG, "k3_nowcast: test"))
    fill_frame = json.dumps({"orderSubscriptionUpdate": {"execution": {
        "type": "EXECUTION_TYPE_FILL", "order": {"id": oid, "cumQuantity": 1}}}})
    return clock, venue, books, app, oid, t_fill, fill_frame


def test_cancel_all_reply_does_not_drop_a_filled_order_and_the_trailing_frame_books_it(
        tmp_path, monkeypatch):
    clock, venue, books, app, oid, t_fill, fill_frame = _run3(tmp_path, monkeypatch)
    assert oid in app.orders and app.orders[oid].cancel_acked is not None   # still tracked
    app.on_private_frame(t_fill + 0.015, fill_frame)                        # 15 ms later
    assert app._urgent_reconcile
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0
    assert app.fills[-1].t_src == "private"
    assert app.stats["mismatches"] == 0
    assert _switch_state(app, "k9_reconciliation")["state"] != "latched"


def test_a_fill_reported_after_the_order_was_dropped_is_still_booked(tmp_path, monkeypatch):
    clock, venue, books, app, oid, t_fill, fill_frame = _run3(tmp_path, monkeypatch)
    # the venue's positions lag the fill, so the routine reconcile sees nothing amiss
    real_positions = venue.positions

    async def lagging_positions():
        return {}
    venue.positions = lagging_positions
    # Past the young period (W5-1): a cancel-acked order no record or frame explains is dropped
    clock[0] += YOUNG_ORDER_S + 0.1          # routine reconcile before the frame: 404, dropped
    frame(books, clock)
    run(app, clock)
    assert oid not in app.orders and oid in app._dropped
    venue.positions = real_positions
    app.on_private_frame(clock[0], fill_frame)   # the fill report trails the drop
    assert app._urgent_reconcile
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0
    assert app.fills[-1].t_src == "private"
    assert app.stats["mismatches"] == 0


def test_k9_ghost_covers_dropped_orders_so_a_late_report_is_not_booked_twice(
        tmp_path, monkeypatch):
    clock, venue, books, app, oid, t_fill, fill_frame = _run3(tmp_path, monkeypatch)
    clock[0] += YOUNG_ORDER_S + 0.1          # past the young period: the gap decides now
    frame(books, clock)
    run(app, clock)
    assert app.stats["mismatches"] == 1 and app.q[SLUG] == 1.0
    assert oid not in app._dropped
    app.on_private_frame(clock[0], fill_frame)   # the trailing report is now ignored
    clock[0] += 1.1
    frame(books, clock)
    run(app, clock)
    assert app.stats["fills"] == 1 and app.q[SLUG] == 1.0


# ---- operator flatten (dashboard FLATTEN, --flatten-on-stop) ------------------------------------
def _long_one(tmp_path, monkeypatch, conv="unverified"):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, config_conv=conv)
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])        # our bid fills: long 1 Up
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q[SLUG] == 1.0
    return clock, venue, books, app


def test_flatten_closes_a_long_at_the_bid_with_one_taker_order_and_pauses(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    n = len(venue.created)
    app.flatten_request = True
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)
    sent = venue.created[n:]
    assert len(sent) == 1
    req = sent[0]
    assert req["intent"] == "ORDER_INTENT_SELL_LONG" and req["price"]["value"] == "0.74"
    assert req["participateDontInitiate"] is False and float(req["quantity"]) == 1.0
    assert venue.pos == 0.0
    assert app.manual_pause is True
    assert app.flatten_result["ok"] is True and app.flatten_result["side"] == "ask"
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q.get(SLUG, 0.0) == 0.0 and app.stats["mismatches"] == 0
    assert len(venue.created) == n + 1          # paused: no new quotes


def test_flatten_closes_a_short_at_the_ask(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, config_conv="yes")
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    venue.pos, app.q[SLUG] = -1.0, -1.0      # short 1 Up (long 1 Down), books agree
    n = len(venue.created)
    asyncio.run(app._flatten(app.window, "test"))
    req = venue.created[-1]
    assert len(venue.created) == n + 1
    assert req["intent"] == "ORDER_INTENT_SELL_SHORT" and req["participateDontInitiate"] is False
    assert app.flatten_result["side"] == "bid" and app.flatten_result["price"] == 0.75
    assert venue.pos == 0.0


def test_flatten_refuses_on_k9_freeze_stale_book_and_does_nothing_when_flat(
        tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    n = len(venue.created)
    app.recon_mismatch = {"since": clock[0], "reason": "test"}
    r = asyncio.run(app._flatten(app.window, "test"))
    assert not r["ok"] and "K9" in r["refused"] and len(venue.created) == n
    app.recon_mismatch = None
    clock[0] += 30.0                             # no book frame for 30 s
    r = asyncio.run(app._flatten(app.window, "test"))
    assert not r["ok"] and r["refused"].startswith("book not usable") and len(venue.created) == n
    venue.pos, app.q[SLUG] = 0.0, 0.0
    frame(books, clock)
    r = asyncio.run(app._flatten(app.window, "test"))
    assert r["ok"] and r["result"] == "already flat" and len(venue.created) == n


@pytest.mark.parametrize("reason,flag,expect", [
    ("interrupted (Ctrl-C)", True, True),
    ("stop requested (dashboard)", True, True),
    ("duration reached", True, True),
    ("kill file: data/live_us/KILL present", True, False),
    ("crash: RuntimeError", True, False),
    ("venue check failed: post-only far bid filled", True, False),
    ("interrupted (Ctrl-C)", False, False),
])
def test_flatten_on_stop_only_on_orderly_stops_and_only_when_asked(
        tmp_path, monkeypatch, reason, flag, expect):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.flatten_on_stop, app.exit_reason = flag, reason
    n = len(venue.created)
    asyncio.run(app._shutdown([], None))
    sells = [r for r in venue.created[n:] if r["intent"] == "ORDER_INTENT_SELL_LONG"]
    assert bool(sells) is expect
    assert venue.orders == []                    # nothing left resting either way


def test_a_booked_fill_on_a_dropped_order_is_not_reported_again_as_late(tmp_path, monkeypatch):
    """Paper smoke run 20261207T160030Z-6669: the dropped record kept its old leaves, so every
    booked fill came back as a `late_fill` (deduplicated, but logged and re-read)."""
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    logged = []
    real_log = app.log

    def spy(kind, **kw):
        logged.append(kind)
        return real_log(kind, **kw)
    app.log = spy
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    app.on_private_frame(clock[0], json.dumps({"order": {"id": oid, "cumQuantity": "1"}}))
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)                              # booked via the lookup, order dropped
    assert app.stats["fills"] == 1 and oid in app._dropped
    assert app._dropped[oid][0].leaves == 0.0
    clock[0] += 1.1
    frame(books, clock)
    run(app, clock)
    assert "late_fill" not in logged and app.stats["fills"] == 1


def test_a_halt_does_not_cancel_a_fresh_flatten_order(tmp_path, monkeypatch):
    """Live run 4: FLATTEN under a K11 halt; the halt's cancel-all ran every tick. A flatten
    order that does not fill at once must get exit_cancel_after_s before the halt cancels it."""
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    venue.bid = 0.70                             # our sell at the book's 0.74 will rest
    app.switches.latch("k11_balance", clock[0], "test")
    asyncio.run(app._flatten(app.window, "test"))
    exit_ids = [o.id for o in app.orders.values() if o.exit]
    assert len(exit_ids) == 1 and len(venue.orders) == 1
    clock[0] += 0.2
    frame(books, clock)
    run(app, clock)
    assert [o["id"] for o in venue.orders] == exit_ids   # still resting under the halt
    clock[0] += app.p.exit_cancel_after_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.orders == []                    # then the halt cancels it


def test_fill_pause_keeps_the_filled_side_flat(env):
    """Whipsaw guard (Gemini round 5): after a bid fill no bid is quoted for fill_pause_s."""
    clock, venue, books, app = env
    app.p = replace(app.p, fill_pause_s=15.0)
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.fills and app.fills[0].side == "bid"
    assert "bid blocked: filled" in (app.decision.reason or "")
    assert not any(o["intent"] == "ORDER_INTENT_BUY_LONG" for o in venue.orders)
    clock[0] += 16.0
    frame(books, clock)
    run(app, clock)
    assert "bid blocked" not in (app.decision.reason or "")


def test_venue_jump_pauses_both_sides(env):
    clock, venue, books, app = env
    app.p = replace(app.p, jump_pause_c=2.0, jump_window_ms=300.0, jump_pause_s=15.0)
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    clock[0] += 0.2
    frame(books, clock, bid=0.71, ask=0.72)            # 3c jump within 300 ms
    run(app, clock)
    assert app.decision.reason.startswith("venue jump pause")
    assert venue.orders == []
    clock[0] += 16.0
    frame(books, clock, bid=0.71, ask=0.72)
    run(app, clock)
    assert not (app.decision.reason or "").startswith("venue jump pause")


def test_ended_windows_are_unsubscribed_after_the_markout_grace(env):
    """Dec 7 paper runs: subscriptions piled up one window at a time and from ~12 on a
    connection the venue stopped sending frames. Ended windows are dropped 120 s after the end."""
    clock, venue, books, app = env
    frame(books, clock, slug=SLUG)
    run(app, clock)
    first = list(app._sub_rids.get(SLUG, []))
    assert len(first) == 2
    slug2 = "cpc-btc-updown-5m-2026-11-29-1018z"
    clock[0] = T0 + 350.0
    venue.market_doc = market(slug=slug2, start=T0 + 300, end=T0 + 600, tick=0.01, fee=0.11)
    frame(books, clock, slug=slug2)
    run(app, clock)
    assert app.window.slug == slug2
    assert not set(first) & set(app.stream.removed)          # still inside the grace
    clock[0] = T0 + 300 + 121.0
    frame(books, clock, slug=slug2)
    asyncio.run(app._settlements(clock[0]))
    assert set(first) <= set(app.stream.removed)
    assert SLUG not in app.subscribed and SLUG not in app._sub_rids


def test_two_fills_in_one_reconcile_net_against_each_other(env):
    """Live run 20261207T223754Z-40866: a bid (0.26) and an ask (0.30) filled inside one
    reconcile. self.q moves only when the reconcile ends, so the ask was booked against q = 0
    as a new short (-0.70) instead of closing the long (+0.30); K11 latched on +1.00."""
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    now = clock[0]
    bid = Order("B1", SLUG, "bid", 0.26, 1.0, 1.0, now, 0.26, intent="ORDER_INTENT_BUY_LONG")
    ask = Order("A1", SLUG, "ask", 0.30, 1.0, 1.0, now, 0.30, intent="ORDER_INTENT_BUY_SHORT")
    n0 = len(app.cashm.flows)
    assert app._on_fill(bid, 1.0, now) == 1.0
    assert app._on_fill(ask, 1.0, now) == -1.0
    flows = [a for _, a in list(app.cashm.flows)[n0:]]
    assert flows == pytest.approx([-0.26, 0.30])
    assert app._q_now(SLUG) == pytest.approx(0.0)
    assert app.fills[-1].rec is not None


def test_a_positions_listing_that_lags_a_booked_fill_is_not_a_mismatch(env):
    """Live run 20261208T002653Z-51490: the order record showed our bid filled, three
    positions reads over 1.5 s still showed the old position, and kill switch 9 booked a ghost
    against a real fill. A listing that still shows the pre-fill position is a REST lag for up
    to POS_LAG_GRACE_S; then the listing catches up and nothing was frozen."""
    clock, venue, books, app = env
    app.p = replace(app.p, exit_min_qty=1e9)     # hold the fill: no exit hides the lag
    frame(books, clock)
    run(app, clock)
    venue.pos_shown = 0.0                         # the listing has not caught up yet
    venue.fill(venue.orders[0]["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.fills and app.q[SLUG] == 1.0
    assert not app.switches.active("k9_reconciliation") and app.stats["mismatches"] == 0
    venue.pos_shown = None                        # caught up
    clock[0] += app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("k9_reconciliation") and app.q[SLUG] == 1.0
    assert SLUG not in app._pos_lag


def test_a_positions_lag_that_outlasts_the_grace_still_freezes(env):
    from strategy.live.app import POS_LAG_GRACE_S
    clock, venue, books, app = env
    app.p = replace(app.p, exit_min_qty=1e9)     # hold the fill: no exit hides the lag
    frame(books, clock)
    run(app, clock)
    venue.pos_shown = 0.0
    venue.fill(venue.orders[0]["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert not app.switches.active("k9_reconciliation")
    clock[0] += POS_LAG_GRACE_S + app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k9_reconciliation") and app.stats["mismatches"] == 1


def test_a_private_position_frame_confirms_a_lagging_listing(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    app._priv_pos[SLUG] = (clock[0] + 1.0, 1.0)  # the venue pushed the new position
    app._prev_reconcile_t = clock[0]
    rc = type("R", (), {})()
    from strategy.live.app import _Recon
    rc = _Recon(q_old=0.0, inferred=1.0, pos={SLUG: 0.0}, gap=-1.0)
    assert app._rest_lag(SLUG, clock[0] + 1.0, rc)
    rc2 = _Recon(q_old=0.0, inferred=0.0, pos={SLUG: 0.0}, gap=-1.0)   # nothing booked
    app._pos_lag.clear()
    app._priv_pos.clear()
    assert not app._rest_lag(SLUG, clock[0] + 1.0, rc2)                # a real mismatch


def test_only_maker_fills_with_a_fresh_mark_feed_the_markout_breaker(env):
    """Dec 8 breaker calibration: taker exits (negative 5 s markout by construction) and marks
    from a stale book must not count toward the markout breaker."""
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    t0 = clock[0]
    maker = Fill(t0, SLUG, "bid", 0.74, 1.0, 0.745, fid="m1", t_src="private")
    exit_ = Fill(t0, SLUG, "ask", 0.73, 1.0, 0.745, exit=True, fid="x1", t_src="private")
    app.fills += [maker, exit_]
    n0 = len(app.risk.markouts)
    clock[0] = t0 + 4.9
    frame(books, clock)                          # a fresh frame just before t + 5 s
    clock[0] = t0 + 5.5
    app._markouts(clock[0])
    assert "5" in maker.marks and "5" in exit_.marks
    assert len(app.risk.markouts) == n0 + 1      # the maker fill only
    stale = Fill(clock[0], SLUG, "bid", 0.74, 1.0, 0.745, fid="m2", t_src="private")
    app.fills.append(stale)
    clock[0] += 9.0                              # no frame since: the 5 s mark is ~4 s old
    app._markouts(clock[0])
    assert "5" in stale.marks and len(app.risk.markouts) == n0 + 1


def _trend_frames(books, clock, mids):
    for dt, bid in mids:
        clock[0] += dt
        frame(books, clock, bid=bid, ask=round(bid + 0.01, 2))


def test_trend_guard_blocks_the_bid_against_a_falling_60s_trend(env):
    """Dec 8 win/loss analysis: fills against the venue's 60 s trend lose. With
    trend_guard_c = 3, a 4c fall over 60 s blocks new bids; the guard needs a full window of
    history before it acts."""
    clock, venue, books, app = env
    app.p = replace(app.p, trend_guard_c=3.0)
    frame(books, clock, bid=0.74, ask=0.75)
    run(app, clock)
    _trend_frames(books, clock, [(20.0, 0.73), (20.0, 0.72), (21.0, 0.70)])
    run(app, clock)
    assert app.decision.reason and "bid blocked: against a -4.0c 60 s trend" in app.decision.reason
    assert not any(w.side == "bid" for w in app.decision.wants)


def test_trend_guard_needs_a_full_window_and_ignores_small_moves(env):
    clock, venue, books, app = env
    app.p = replace(app.p, trend_guard_c=3.0)
    frame(books, clock, bid=0.74, ask=0.75)
    run(app, clock)
    _trend_frames(books, clock, [(10.0, 0.70)])          # 4c in 10 s: not a full 60 s window
    run(app, clock)
    assert "trend" not in (app.decision.reason or "")
    _trend_frames(books, clock, [(55.0, 0.69)])          # 60 s+ now, but only -1c since then
    run(app, clock)
    assert app._trend(SLUG, books.books[SLUG], 60.0) is not None
    assert "trend" not in (app.decision.reason or "")


def test_next_pilot_has_identical_strategy_parameters_in_both_arms():
    from config import loader
    from strategy.live.params import LiveParams
    p = LiveParams.from_config(loader.load("live_us"))
    assert p.trend_guard_c == 0.0
    start_b = p.horizon_s                                # odd window: arm B
    arm, pb = p.arm(start_b)
    assert arm == "B" and pb.trend_guard_c == p.trend_guard_c
    assert pb.k_side_block == p.k_side_block
    assert pb.gtd_s == p.gtd_s
    assert p.arm(0)[0] == "A"


def test_a_window_an_earlier_run_left_open_is_settled_in_the_ledger_only(tmp_path, monkeypatch):
    """Dec 8: a run stopped holding 3 contracts; the venue settled them after it ended, the
    ledger never did, and the dashboard marked them at a stale price. At start the app books
    such a settlement in the ledger, without a cash flow (the payout is already in the balance)."""
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, "unverified")
    venue = FakeVenue(guard, clock)
    books = VenueBooks()
    ledger = Ledger(tmp_path / "ledger")
    old = "cpc-btc-updown-5m-2026-11-29-1000z"
    ledger.record_fill("old:1", order_id="o-old", market_slug=old, intent="ORDER_INTENT_BUY_LONG",
                       side="bid", price="0.20", qty="3", liquidity="maker", local_ts=clock[0])
    assert ledger.positions() == {old: Decimal("3")}
    app = LiveApp(venue, guard, LiveParams(require_gtd=False), "unverified",
                  EventLog(tmp_path / "ev"), FakeFeed(clock), books, FakeStream(),
                  clock_probe=lambda: (0.0, 0.1), ledger=ledger)
    app.gtd_checked = app.conv_checked = True
    frame(books, clock)
    run(app, clock)                                   # the first reconcile captures the start
    assert old in app.settle_due and old in app._ledger_only_settle
    flows_before = list(app.cashm.flows)
    venue.market_doc = market(resolved_up=False, slug=old)
    clock[0] += 16.0                                  # past the 15 s retry of an unresolved lookup
    asyncio.run(app._settlements(clock[0]))
    assert old not in app.settle_due and ledger.positions() == {}
    assert ledger.expected_cash() == Decimal("-0.60")   # bought 3 at 0.20, Down won: no payout
    assert list(app.cashm.flows) == flows_before        # no cash flow for an old payout


def test_a_new_quote_needs_a_margin_below_the_risk_limit_and_a_resting_one_does_not():
    """Dec 8: p_fair jittering around the window worst-case limit placed and cancelled the same
    bid every few hundred ms. New quotes must clear the limit by LIMIT_PLACE_MARGIN; a resting
    quote is held to the limit itself, so it does not flip back and forth."""
    from strategy.live.risk import LIMIT_PLACE_MARGIN, Risk
    p = LiveParams(l_w_usd=5.0, d_max_usd_per_bp=1e9, v_max_usd=1e9)
    r = Risk(p)
    q, size = 5.0, 1.0
    p_fair = 5.0 * (1 - LIMIT_PLACE_MARGIN / 2) / (q + size)   # worst case between the bounds
    assert "bid" in r.blocked_sides(q, p_fair, 1.0, size=size)               # new: blocked
    assert "bid" not in r.blocked_sides(q, p_fair, 1.0, resting_bid=1.0, size=size)  # resting: kept
    assert "bid" in r.blocked_sides(q, 5.0 / 6.0 + 0.001, 1.0, resting_bid=1.0, size=size)


# ---- dashboard WIND DOWN (2026-12-08) --------------------------------------------------------

def _tick_until(app, clock, books, pred, *, slug=SLUG, n=30, step=1.1):
    """Advance the fake clock and tick until `pred()` holds. The steps clear the one-second
    forced-reconcile gap, so a cancel is read back within a tick or two."""
    for _ in range(n):
        if pred():
            return True
        clock[0] += step
        frame(books, clock, slug=slug)
        run(app, clock)
    return pred()


def test_wind_down_with_nothing_open_stops_on_its_own(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert venue.orders
    n = len(venue.created)
    app.wind_down = True
    run(app, clock)                              # the resting quote is cancelled, not replaced
    assert app.decision.reason == "winding down" and venue.orders == []
    assert not app.stop_request
    assert _tick_until(app, clock, books, lambda: app.stop_request)
    assert app.exit_reason == WIND_DOWN_DONE
    assert len(venue.created) == n                # no quote and no taker order on the way out


def test_wind_down_keeps_only_a_reducing_quote_for_an_open_position(tmp_path, monkeypatch):
    """Wind-down opens nothing new (user, 2026-12-09): long 1, it may only offer to sell <= 1."""
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.wind_down = True
    n = len(venue.created)
    for _ in range(4):
        clock[0] += 1.6
        frame(books, clock)
        run(app, clock)
    d = app._decide(app.window, clock[0])
    assert all(x.side == "ask" and x.qty <= 1.0 for x in d.wants)
    assert "winding down: reduce only" in (d.reason or "")
    new = venue.created[n:]
    assert all(r["intent"] == "ORDER_INTENT_SELL_LONG" and float(r["quantity"]) <= 1.0 for r in new)
    assert not app.stop_request


def test_wind_down_flattens_what_is_still_open_at_the_stop(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.wind_down = True
    clock[0] = app.window.end - app.p.stop_quoting_s + 1.0
    n = len(venue.created)
    frame(books, clock)
    run(app, clock)
    takers = [r for r in venue.created[n:] if r["participateDontInitiate"] is False]
    assert len(takers) == 1 and takers[0]["intent"] == "ORDER_INTENT_SELL_LONG"
    assert app.flatten_result["ok"] is True and "wind-down" in app.flatten_result["why"]
    assert venue.pos == 0.0
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q.get(SLUG, 0.0) == 0.0
    assert app._wind_down_wait() in (None, f"waiting: settlement of {SLUG}")


def test_flatten_at_t90_closes_the_position_and_keeps_running(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, flatten_at_s=90.0)
    app.risk.p = app.p
    d = app._decide(app.window, app.window.end - 100)
    assert not (d.reason or "").startswith("flatten zone")
    clock[0] = app.window.end - 89.0
    n = len(venue.created)
    frame(books, clock)
    run(app, clock)
    takers = [r for r in venue.created[n:] if r["participateDontInitiate"] is False]
    assert len(takers) == 1 and takers[0]["intent"] == "ORDER_INTENT_SELL_LONG"
    assert "flatten at T-90" in app.flatten_result["why"]
    assert app.manual_pause is False and not app.stop_request      # keeps running
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q.get(SLUG, 0.0) == 0.0
    assert app._decide(app.window, clock[0]).reason.startswith("flatten zone")
    m = len(venue.created)
    clock[0] += 1.6
    frame(books, clock)
    run(app, clock)
    assert len(venue.created) == m                                  # no quotes in the zone


def test_flatten_at_t90_off_by_default_and_flat_sends_nothing(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    app.p = replace(app.p, flatten_at_s=90.0)
    clock[0] = app.window.end - 80.0
    n = len(venue.created)
    frame(books, clock)
    run(app, clock)
    assert not [r for r in venue.created[n:] if r["participateDontInitiate"] is False]


def test_step_inside_quotes_one_tick_inside_a_stale_wide_spread(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    step_inside_min_spread=0.03, step_inside_age_s=1.5,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    app.q[SLUG] = 0.0
    frame(books, clock, bid=0.40, ask=0.44)          # 4c spread appears
    assert app._decide(w, clock[0]).wants == []      # not stale yet
    for _ in range(4):
        clock[0] += 0.5
        frame(books, clock, bid=0.40, ask=0.44)
        d = app._decide(w, clock[0])
    assert {(x.side, x.price) for x in d.wants} == {("bid", 0.41), ("ask", 0.43)}
    clock[0] += 0.5
    frame(books, clock, bid=0.42, ask=0.43)          # someone narrows it: pull
    assert app._decide(w, clock[0]).wants == []


def test_step_inside_pulls_a_quote_after_its_life(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    step_inside_min_spread=0.03, step_inside_age_s=1.0,
                                    step_inside_life_s=3.0, reduce_outside_band=False,
                                    flatten_at_s=0.0)
    w = app.window
    app.q[SLUG] = 0.0
    for _ in range(4):
        frame(books, clock, bid=0.40, ask=0.44)
        d = app._decide(w, clock[0])
        clock[0] += 0.5
    assert len(d.wants) == 2
    for _ in range(8):
        clock[0] += 0.5
        frame(books, clock, bid=0.40, ask=0.44)
        d = app._decide(w, clock[0])
    assert d.wants == []


def test_wind_down_flat_quotes_nothing(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    app.wind_down = True
    assert app._decide(app.window, clock[0]).reason == "winding down"


def test_wind_down_run_loop_stops_by_itself_and_never_sends_a_taker_order(env):
    clock, venue, books, app = env
    app.flatten_on_stop = True                   # would flatten an orderly stop; this one must not
    frame(books, clock)

    async def go():
        async def ticker():                      # the fake clock moves with the loop
            while True:
                clock[0] += 0.2
                frame(books, clock)
                await asyncio.sleep(0.01)
        tk = asyncio.create_task(ticker())
        task = asyncio.create_task(app.run(duration_s=None))
        for _ in range(400):
            await asyncio.sleep(0.01)
            if venue.orders:
                break
        app.wind_down = True
        try:
            return await asyncio.wait_for(task, 10)
        finally:
            tk.cancel()

    out = asyncio.run(go())
    assert app.exit_reason == WIND_DOWN_DONE and out["placed"] >= 1
    assert venue.orders == [] and app.flatten_result is None
    assert all(r["participateDontInitiate"] for r in venue.created)


def test_wind_down_stop_never_flattens_even_with_flatten_on_stop(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.flatten_on_stop, app.exit_reason = True, WIND_DOWN_DONE
    n = len(venue.created)
    asyncio.run(app._shutdown([], None))
    assert not [r for r in venue.created[n:] if r["intent"] == "ORDER_INTENT_SELL_LONG"]
    assert app.flatten_result is None and venue.orders == []


def test_wind_down_status_says_what_it_waits_for(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    snap = app.snapshot()
    assert snap["wind_down"] is False and snap["wind_down_status"] is None
    app.wind_down = True
    assert app.snapshot()["wind_down_status"] == "waiting: 1 open orders"
    assert app.snapshot()["wind_down"] is True


# ---- post-only crosses reported on a private frame (Dec 8: 34 never reached the breaker) ----

POSTONLY_TEXT = "Order may participate but not initiate in the market"


def _reject_frame(oid: str, *, text: str = POSTONLY_TEXT,
                  reason: str = "ORD_REJECT_REASON_EXCHANGE_OPTION") -> str:
    """A private order frame as the venue sends a post-only cross (Dec 8 raw log): the state is
    on the order record, the text and reason on the execution that carries it."""
    return json.dumps({"requestId": "pl-rec-0", "subscriptionType": "SUBSCRIPTION_TYPE_ORDER",
                       "orderSubscriptionUpdate": {"execution": {
                           "id": f"E-{oid}", "type": "EXECUTION_TYPE_REJECTED", "text": text,
                           "orderRejectReason": reason,
                           "order": {"id": oid, "cumQuantity": 0, "leavesQuantity": 0,
                                     "state": "ORDER_STATE_REJECTED"}}}})


def test_reject_frame_that_beats_the_create_response_is_counted_once_it_is_stored(env):
    clock, venue, books, app = env
    orig = venue.create

    async def frame_first(req):                  # the venue's frame arrives before the answer
        oid = f"o{venue.n + 1}"
        app.on_private_frame(clock[0], _reject_frame(oid))
        r = await orig(req)
        venue.orders = [o for o in venue.orders if o["id"] != oid]   # and it refused the quote
        venue.docs[oid]["state"] = "ORDER_STATE_REJECTED"
        return r

    venue.create = frame_first
    frame(books, clock)
    run(app, clock)
    venue.create = orig
    assert app.stats["postonly_rejected"] == 1
    assert [k for _, k in app.risk.orders] == ["postonly"]          # reclassified, not added
    assert app._priv_final["o1"][0] == "ORDER_STATE_REJECTED"
    ev = [e for e in app.recent if e["kind"] == "postonly_reject"]
    assert len(ev) == 1 and ev[0]["source"] == "private_ws" and ev[0]["id"] == "o1"
    # the order leaves through the usual terminal path at the next reconcile
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert "o1" not in app.orders and "o1" in app._dropped
    assert app.stats["postonly_rejected"] == 1


def test_repeated_reject_frames_count_once_and_leave_one_risk_entry(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.orders = []                            # the venue refused it: nothing rests
    venue.docs[oid]["state"] = "ORDER_STATE_REJECTED"
    for _ in range(3):
        app.on_private_frame(clock[0], _reject_frame(oid))
    assert app.stats["postonly_rejected"] == 1
    assert [k for _, k in app.risk.orders] == ["postonly"]
    assert app.snapshot()["stats"]["postonly_rejected"] == 1


def test_a_rejection_that_is_not_a_post_only_cross_is_not_counted(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    app.on_private_frame(clock[0], _reject_frame(oid, text="Insufficient funds",
                                                 reason="ORD_REJECT_REASON_OTHER"))
    assert app.stats["postonly_rejected"] == 0
    assert app._priv_final[oid][0] == "ORDER_STATE_REJECTED"   # still terminal, still dropped
    assert len(app._early_private) == 0          # a frame for a tracked order is not held


def test_an_early_frame_for_an_unknown_order_expires_unapplied(env):
    clock, venue, books, app = env
    app.on_private_frame(clock[0], _reject_frame("never-ours"))
    assert len(app._early_private) == 1
    clock[0] += 6.0                               # past EARLY_PRIVATE_S
    app.on_private_frame(clock[0], _reject_frame("also-not-ours"))
    assert [oid for _, oid, _ in app._early_private] == ["also-not-ours"]
    assert app.stats["postonly_rejected"] == 0


# ---- fee: the window's coefficient, not the configured theta (Dec 7 charge: $0.05) ---------

def test_taker_fee_uses_the_windows_coefficient_and_matches_the_dec7_charge(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert app.window.fee_coefficient == 0.11 and app._taker_theta() == 0.11
    o = Order("ex", SLUG, "ask", 0.62, 2.0, 2.0, clock[0], 0.62, exit=True,
              intent="ORDER_INTENT_SELL_LONG")
    # 0.11 x 2 x 0.62 x 0.38 = 0.0518, rounded to the cent; 0.0695 would give $0.03
    assert app._taker_fee_delta(o, 0.0, 2.0) == Decimal("0.05")
    app.window = replace(app.window, fee_coefficient=None)  # unknown: the configured fallback
    assert app._taker_theta() == app.p.api_taker_theta
    assert app._taker_fee_delta(o, 0.0, 2.0) == us_taker_fee(f"{app.p.api_taker_theta}", "2",
                                                             "0.62")


# ---- hot log: the book's age at the wire ---------------------------------------------------

def test_hot_log_book_age_at_the_wire_is_age_at_send_plus_limiter_wait(env):
    clock, venue, books, app = env
    hot = []
    app._write = lambda stream, rec, **kw: hot.append(rec) if stream == "hot" else None
    orig = venue.create

    async def slow_wire(req):                    # the limiter wait is the time before the wire
        r = await orig(req)
        WIRE_MS.set(0.0)                         # the whole call counts as our wait
        return r

    venue.create = slow_wire
    frame(books, clock)
    run(app, clock)
    venue.create = orig
    (rec,) = [r for r in hot if r["kind"] == "order"]
    assert rec["book_age_at_wire_ms"] == pytest.approx(
        rec["book_age_at_send_ms"] + rec["limiter_wait_ms"], abs=0.002)


# ---- the summary survives an interrupted shutdown (run 66676) -------------------------------

class _Capture:
    """The durable log's surface the summary reads and writes."""
    failed, dropped, records, root = None, 0, {}, None

    def __init__(self):
        self.written = {}

    def flush(self):
        pass

    def write_json(self, name, obj):
        self.written[name] = obj


def test_summary_is_written_even_when_a_cancellation_interrupts_shutdown(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    app.capture, app.run_id = _Capture(), "t-interrupted"

    async def cancelled(slugs=None):             # Ctrl-C lands inside the shutdown's cancel
        raise asyncio.CancelledError()

    venue.cancel_all = cancelled
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(app._shutdown([], None))
    assert "summary_t-interrupted.json" in app.capture.written
    assert app.capture.written["summary_t-interrupted.json"]["run_id"] == "t-interrupted"


def test_wind_down_before_the_venue_checks_stops_without_placing_their_orders(checked):
    """The checks place orders of their own; a wind-down that starts first places none."""
    clock, venue, books, app = checked(convention="yes")
    app.wind_down = True
    frame(books, clock)
    run(app, clock)
    assert app.stop_request and app.exit_reason == WIND_DOWN_DONE
    assert venue.created == [] and not app.checks


# ---- late inventory ramp and the R1 fix (council 2026-12-08) -----------------------------------
def _decide_env(tmp_path, monkeypatch, **p_over):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, config_conv="yes")
    app.p = replace(app.p, **p_over)
    app.risk.p = app.p
    frame(books, clock)
    asyncio.run(app._windows(clock[0]))
    app.k[SLUG], app.k_ours[SLUG] = K, K
    return clock, books, app


def test_k_side_block_keeps_the_reducing_quote(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0, k_side_block=True)
    w = app.window
    app.feed.level = K + 5                      # index above K: R1 blocks the ask
    app.q[SLUG] = 0.0
    d = app._decide(w, clock[0])
    assert {x.side for x in d.wants} == {"bid"} and "k-side block: ask" in d.reason
    app.q[SLUG] = 2.0                           # long: the ask reduces q, so it stays
    d = app._decide(w, clock[0])
    assert "ask" in {x.side for x in d.wants}
    assert "(kept: reduces q)" in d.reason
    app.feed.level = K - 5                      # index below K: R1 blocks the bid
    app.q[SLUG] = -2.0                          # short: the bid reduces q, so it stays
    d = app._decide(w, clock[0])
    assert "bid" in {x.side for x in d.wants} and "(kept: reduces q)" in d.reason


def test_reduce_outside_band_quotes_only_the_reducing_side(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, band_hysteresis=0.0)
    w = app.window
    m = abs(app.books.get(SLUG).mid - 0.5)
    band = dict(min_abs_moneyness=round(m + 0.05, 6), max_abs_moneyness=0.5)
    app.p = replace(app.p, **band)               # the current mid is now outside the band
    app.q[SLUG] = 2.0
    assert app._decide(w, clock[0]).reason == "outside moneyness band"   # switch off: no quote
    app.p = replace(app.p, reduce_outside_band=True)
    app.q[SLUG] = 2.0                            # long: only the ask, which reduces q
    d = app._decide(w, clock[0])
    assert {x.side for x in d.wants} == {"ask"} and "reduce only" in d.reason
    app.q[SLUG] = -2.0                           # short: only the bid
    d = app._decide(w, clock[0])
    assert {x.side for x in d.wants} == {"bid"}
    app.q[SLUG] = 0.0                            # flat: nothing to reduce, so no quote
    assert app._decide(w, clock[0]).reason == "outside moneyness band"
    app.q[SLUG] = 2.0                            # other no-quote rules still apply
    app.p = replace(app.p, stop_quoting_s=w.end - clock[0] + 1)
    assert app._decide(w, clock[0]).reason == "last seconds"


def test_reduce_outside_band_is_an_ab_key():
    from strategy.live.params import AB_KEYS
    assert "reduce_outside_band" in AB_KEYS


def test_late_budget_blocks_adding_bid_in_decide(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, late_inv_start_s=250.0,
                                    late_v_floor_usd=0.30, v_max_usd=1.5, stop_quoting_s=5.0,
                                    delta_latency_frac=1e6)
    w = app.window
    app.q[SLUG] = 1.0
    app.feed.level = K                          # fair near 0.5: sd of x = 2 is about 1.0
    early = app._decide(w, clock[0])            # 200 s left: budget 1.26, the bid is kept
    assert "bid" in {x.side for x in early.wants}, early.reason
    clock[0] = w.end - 75.0                     # 75 s left: budget 0.62 against sd 1.0
    frame(books, clock)
    app.feed.level = K                          # fair near 0.5: sd of x = 2 is about 1.0
    late = app._decide(w, clock[0])
    assert late.reason is not None and "late terminal sd" in late.reason, late.reason
    assert "bid" not in {x.side for x in late.wants}


def test_exit_manager_keeps_flat_gamma_late(tmp_path, monkeypatch):
    """The late gamma ramp is for quotes only: `_exit` values the hold with the flat inv_gamma,
    so a late window does not fire taker exits the calibration never fires (council review,
    2026-12-08)."""
    import strategy.live.app as app_mod
    clock, books, app = _decide_env(tmp_path, monkeypatch, inv_gamma=0.02,
                                    late_inv_start_s=180.0, late_gamma_mult=4.0)
    seen = []
    real = app_mod.exit_decision

    def spy(*a, **kw):
        seen.append(kw.get("gamma"))
        return real(*a, **kw)
    monkeypatch.setattr(app_mod, "exit_decision", spy)
    w = app.window
    app.q[SLUG] = 5.0
    clock[0] = w.end - 70.0                     # deep in the ramp: quotes use ~0.08
    frame(books, clock)
    app._decide(w, clock[0])
    assert seen and all(g == pytest.approx(0.02) for g in seen)


def test_place_rechecks_the_maker_cutoff_at_send_time(tmp_path, monkeypatch):
    """Drill: the decision is taken before the 60 s cutoff, then awaited reads carry the clock
    past it. `_place` refuses the maker create; a risk exit still goes (council review,
    2026-12-08)."""
    from strategy.live.quoter import Want
    clock, books, app = _decide_env(tmp_path, monkeypatch, stop_quoting_s=60.0)
    app.g.sync(10.0, [], {})                    # as the first reconcile does
    w = app.window
    clock[0] = w.end - 59.5                     # past the cutoff by the time we send
    n0 = len(app.c.created)
    asyncio.run(app._place(w, Want("bid", 0.40, 1.0), 0.45))
    assert len(app.c.created) == n0 and app.stats["cutoff_skips"] == 1
    clock[0] = w.end - 61.0                     # before the cutoff: sent
    asyncio.run(app._place(w, Want("bid", 0.40, 1.0), 0.45))
    assert len(app.c.created) == n0 + 1


def test_late_params_reject_non_finite():
    from strategy.live.params import LiveParams
    for kw in ({"late_inv_start_s": float("nan")}, {"late_inv_start_s": float("inf")},
               {"late_gamma_mult": float("inf")}, {"late_gamma_mult": float("nan")}):
        with pytest.raises(ValueError):
            LiveParams(**kw)


# ---- an exit that fills as maker pays no taker fee (K11 halt, 2026-12-09) --------------------

def _exec_frame(oid: str, eid: str, qty: float, aggressor: bool) -> str:
    return json.dumps({"orderSubscriptionUpdate": {"execution": {
        "id": eid, "type": "EXECUTION_TYPE_FILL", "lastShares": f"{qty:.4f}",
        "aggressor": aggressor, "commissionNotionalCollected": {"value": "0.0000"},
        "order": {"id": oid, "cumQuantity": qty, "leavesQuantity": 0}}}})


def _fee_env(tmp_path, monkeypatch):
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, "unverified")
    venue = FakeVenue(guard, clock)
    books = VenueBooks()
    ledger = Ledger(tmp_path / "ledger")
    app = LiveApp(venue, guard, LiveParams(require_gtd=False), "unverified",
                  EventLog(tmp_path / "ev"), FakeFeed(clock), books, FakeStream(),
                  clock_probe=lambda: (0.0, 0.1), ledger=ledger)
    app.gtd_checked = app.conv_checked = True

    async def sleep(dt):
        clock[0] += dt

    app._sleep = sleep
    asyncio.run(app.clock_check(clock[0]))
    frame(books, clock)
    run(app, clock)
    app.cashm.check(clock[0], venue.cash, 0.0)
    return clock, venue, ledger, app


def test_exit_filled_as_maker_books_no_taker_fee(tmp_path, monkeypatch):
    clock, venue, ledger, app = _fee_env(tmp_path, monkeypatch)
    o = Order("fx1", SLUG, "bid", 0.25, 2.0, 2.0, clock[0], 0.245, exit=True,
              intent="ORDER_INTENT_BUY_LONG")
    app.orders[o.id] = o
    app.on_private_frame(clock[0], _exec_frame(o.id, "e1", 2.0, aggressor=False))
    app._on_fill(o, 2.0, clock[0])
    o.leaves = 0.0
    f = app.fills[-1]
    assert f.fee_gross == 0.0 and f.rec["liquidity"] == "maker"
    row = [r for r in ledger.rows() if r.get("type") == "fill"][-1]
    assert row["liquidity"] == "maker"
    assert app.cashm.fee_slack == pytest.approx(0.0)


def test_exit_booked_as_taker_is_refunded_when_the_venue_shows_maker(tmp_path, monkeypatch):
    clock, venue, ledger, app = _fee_env(tmp_path, monkeypatch)
    o = Order("fx2", SLUG, "bid", 0.25, 2.0, 2.0, clock[0], 0.245, exit=True,
              intent="ORDER_INTENT_BUY_LONG")
    app.orders[o.id] = o
    before = app.cashm.expected(0.0)
    app._on_fill(o, 2.0, clock[0])                 # booked before the frame: taker fee assumed
    o.leaves = 0.0
    gross = float(app._taker_fee_delta(o, 0.0, 2.0))
    assert gross > 0 and app.fills[-1].fee_gross == pytest.approx(gross)
    app.on_private_frame(clock[0], _exec_frame(o.id, "e2", 2.0, aggressor=False))
    flow = position_flow(0.0, "bid", 0.25, 2.0)
    assert app.cashm.expected(0.0) == pytest.approx(before + flow)   # fee refunded
    assert app.cashm.fee_slack == pytest.approx(0.0)
    # a repeat of the same execution is a no-op
    app.on_private_frame(clock[0], _exec_frame(o.id, "e2", 2.0, aggressor=False))
    assert app.cashm.expected(0.0) == pytest.approx(before + flow)


def test_exit_taker_execution_keeps_its_fee(tmp_path, monkeypatch):
    clock, venue, ledger, app = _fee_env(tmp_path, monkeypatch)
    o = Order("fx3", SLUG, "bid", 0.25, 2.0, 2.0, clock[0], 0.245, exit=True,
              intent="ORDER_INTENT_BUY_LONG")
    app.orders[o.id] = o
    app.on_private_frame(clock[0], _exec_frame(o.id, "e3", 2.0, aggressor=True))
    app._on_fill(o, 2.0, clock[0])
    assert app.fills[-1].fee_gross == pytest.approx(float(app._taker_fee_delta(o, 0.0, 2.0)))
    assert app.fills[-1].rec["liquidity"] == "taker"


def _exec_frame_px(oid: str, eid: str, qty: float, px: float, fee: str) -> str:
    return json.dumps({"orderSubscriptionUpdate": {"execution": {
        "id": eid, "type": "EXECUTION_TYPE_FILL", "lastShares": f"{qty:.4f}",
        "lastPx": {"value": f"{px:.4f}"}, "aggressor": True,
        "commissionNotionalCollected": {"value": fee},
        "order": {"id": oid, "cumQuantity": qty, "leavesQuantity": 0}}}})


@pytest.mark.parametrize("frame_first", [True, False])
def test_taker_exit_price_improvement_and_venue_fee_are_booked(tmp_path, monkeypatch,
                                                               frame_first):
    """Dec 9 K11: a T-90 flatten bid 0.43 filled at 0.41 with a 2c fee; the app booked 0.43
    and 3c. The cash model must end where the venue's cash does, frame before or after."""
    clock, venue, ledger, app = _fee_env(tmp_path, monkeypatch)
    o = Order("fx4", SLUG, "bid", 0.43, 1.0, 1.0, clock[0], 0.365, exit=True,
              intent="ORDER_INTENT_BUY_LONG")
    app.orders[o.id] = o
    before = app.cashm.expected(0.0)
    fr = _exec_frame_px(o.id, "e4", 1.0, 0.41, "0.0200")
    if frame_first:
        app.on_private_frame(clock[0], fr)
    app._on_fill(o, 1.0, clock[0])
    o.leaves = 0.0
    if not frame_first:
        app.on_private_frame(clock[0], fr)
    # the venue's commission is the gross fee; the cash model nets the API rebate as elsewhere
    venue_cash_change = -0.41 - 0.02 * (1.0 - app.p.taker_rebate)
    assert app.cashm.expected(0.0) == pytest.approx(before + venue_cash_change)
    app.on_private_frame(clock[0], fr)              # a repeat is a no-op
    assert app.cashm.expected(0.0) == pytest.approx(before + venue_cash_change)


def test_close_inside_prices_the_closing_quote_harder_but_never_crosses(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    app.q[SLUG] = 0.0
    frame(books, clock, bid=0.40, ask=0.45)
    flat = {x.side: x.price for x in app._decide(w, clock[0]).wants}
    app.q[SLUG] = 1.0                                   # long 1: the ask closes it
    base = {x.side: x.price for x in app._decide(w, clock[0]).wants}
    app.p = replace(app.p, close_inside_c=2.0)
    d = {x.side: x.price for x in app._decide(w, clock[0]).wants}
    assert "ask" in base and d["ask"] == pytest.approx(max(base["ask"] - 0.02, 0.41))
    assert d.get("bid") == base.get("bid")              # the opening side is untouched
    app.p = replace(app.p, close_inside_c=20.0)         # never at or through the bid
    d = {x.side: x.price for x in app._decide(w, clock[0]).wants}
    assert d["ask"] == pytest.approx(0.41)
    app.q[SLUG] = 0.0
    assert {x.side: x.price for x in app._decide(w, clock[0]).wants} == flat


def test_close_ramp_grows_from_the_position_open_to_the_flatten_time(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    frame(books, clock, bid=0.30, ask=0.45)
    app.q[SLUG] = -1.0                                  # short 1: the bid closes it
    base = {x.side: x.price for x in app._decide(w, clock[0]).wants}["bid"]
    app.p = replace(app.p, close_ramp_c=4.0)
    app._pos_open_t[SLUG] = clock[0]
    assert {x.side: x.price for x in app._decide(w, clock[0]).wants}["bid"] == pytest.approx(base)
    t_open = clock[0]
    clock[0] = t_open + (w.end - t_open) / 2
    frame(books, clock, bid=0.30, ask=0.45)
    d = {x.side: x.price for x in app._decide(w, clock[0]).wants}
    assert d["bid"] == pytest.approx(min(base + 0.02, 0.44))


def test_lock_win_stops_quoting_a_won_window_once_flat(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    app.q[SLUG] = 0.0
    frame(books, clock, bid=0.40, ask=0.45)
    assert app._decide(w, clock[0]).wants                 # off: quotes
    app.p = replace(app.p, lock_win_c=3.0)
    assert app._decide(w, clock[0]).wants                 # no fills yet: quotes
    mk = lambda c: Fill(t=clock[0], slug=SLUG, side="bid", price=0.4, qty=1.0, mid=None, cash=c)  # noqa: E731
    app.window_fills[SLUG] = [mk(-0.40), mk(0.42)]       # up 2c: below the lock
    assert app._decide(w, clock[0]).wants
    app.window_fills[SLUG] = [mk(-0.40), mk(0.43)]       # up 3c, flat: locked
    d = app._decide(w, clock[0])
    assert not d.wants and d.reason.startswith("locked")
    # Latched (Codex audit #30): a fill racing the lock's cancel can't reopen the window; while
    # holding, only the quote that brings q back to 0 is offered.
    app.q[SLUG] = 1.0
    assert {x.side for x in app._decide(w, clock[0]).wants} == {"ask"}
    app.q[SLUG] = 0.0
    app.window_fills[SLUG] = [mk(-0.40), mk(0.38)]       # flat and now down: still latched
    assert app._decide(w, clock[0]).reason.startswith("locked")
    app._locked.clear()            # a fresh window: down, flat, early: quotes
    app.p = replace(app.p, lock_flat_after_s=60.0)
    assert app._decide(w, clock[0]).wants
    app.p = replace(app.p, lock_flat_after_s=w.end - clock[0] + 1)
    assert app._decide(w, clock[0]).reason.startswith("locked: flat in the last")


def test_delta_cap_blocks_opening_quotes_late_near_k_but_never_the_close(tmp_path, monkeypatch):
    from strategy.live.app import delta_10s_c
    assert delta_10s_c(0.5, 240) < delta_10s_c(0.5, 110)
    assert delta_10s_c(0.9, 110) < delta_10s_c(0.6, 110)
    # phi(z) at P(Up) 0.7 (z ~ 0.524) is ~0.3477
    assert abs(delta_10s_c(0.7, 240) - 100 * 0.3477 * (10 / 200) ** 0.5) < 0.05
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    frame(books, clock, bid=0.40, ask=0.45)
    app.q[SLUG] = 0.0
    assert app._decide(w, clock[0]).wants
    app.p = replace(app.p, delta_cap_c=0.01)              # any realistic swing exceeds 0.01c
    d = app._decide(w, clock[0])
    assert not d.wants and "10 s move" in (d.reason or "")
    app.q[SLUG] = 1.0                                     # long: the ask closes it, still quoted
    sides = {x.side for x in app._decide(w, clock[0]).wants}
    assert sides == {"ask"}


def test_timed_flatten_waits_while_halted_then_closes_once_the_halt_clears(tmp_path, monkeypatch):
    """Codex audit #1: halts never trade on their own; the T-90 flatten waits for the halt."""
    from strategy.live.app import K11
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, flatten_at_s=90.0)
    app.switches.latch(K11, clock[0], "test: unexplained balance change")
    clock[0] = app.window.end - 89.0
    n = len(venue.created)
    frame(books, clock)
    run(app, clock)
    assert not [r for r in venue.created[n:] if r["participateDontInitiate"] is False]
    assert app.window.slug not in app._wd_flattened          # not used up: it retries
    app.switches.release(K11, clock[0])
    clock[0] += 1.0
    frame(books, clock)
    run(app, clock)
    takers = [r for r in venue.created[n:] if r["participateDontInitiate"] is False]
    assert len(takers) == 1 and takers[0]["intent"] == "ORDER_INTENT_SELL_LONG"


def test_maker_fence_refuses_at_send_time(tmp_path, monkeypatch):
    """Codex audit #6, #7, #9: the decision is from the tick's start; the send re-checks."""
    from strategy.live.app import K11
    from venues.pm_us.markets import Window as _W  # noqa: F401  (type only)
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=90.0)
    w = app.window
    from strategy.live.quoter import Want
    bid = Want("bid", 0.40, 1.0)
    app.q[SLUG] = 0.0
    assert app._maker_fence(w, bid, 0.0) is None
    app.manual_pause = True
    assert "paused" in app._maker_fence(w, bid, 0.0)
    app.manual_pause = False
    app.stop_request = True
    assert "stop" in app._maker_fence(w, bid, 0.0)
    app.stop_request = False
    app.switches.latch(K11, clock[0], "test")
    assert "halted" in app._maker_fence(w, bid, 0.0)
    app.switches.release(K11, clock[0])
    app.gtd_on = False
    app.p = replace(app.p, require_gtd=True, gtd_s=10.0)
    assert "good-till-date" in app._maker_fence(w, bid, 0.0)
    app.gtd_on = True
    app.wind_down = True
    assert app._maker_fence(w, bid, 0.0) == "winding down"            # opening: refused
    assert app._maker_fence(w, Want("ask", 0.45, 1.0), 1.0) is None   # reducing a long: allowed


def test_reduce_only_sizes_the_close_to_a_partial_position(tmp_path, monkeypatch):
    """Codex audit #10, #32: reduce-only must never quote past flat; a 0.30 long gets a 0.30 ask."""
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    w = app.window
    frame(books, clock, bid=0.40, ask=0.45)
    app.q[SLUG] = 0.30
    app.wind_down = True
    d = app._decide(w, clock[0])
    assert d.reduce_only and [(x.side, x.qty) for x in d.wants] == [("ask", pytest.approx(0.30))]
    app.wind_down = False
    app._locked.add(SLUG)                                  # a latched lock: same rule
    d = app._decide(w, clock[0])
    assert d.reduce_only and all(x.side == "ask" and x.qty <= 0.30 + 1e-9 for x in d.wants)


def test_a_failed_reconcile_holds_quotes_until_one_succeeds(tmp_path, monkeypatch):
    """Codex audit #18: the hold lasted one tick because the read timestamps had advanced."""
    clock = [T0 + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    app.feed.level = K * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)
    real = app._reconcile

    async def broken(*a, **k):
        # Codex's case: positions were read (timestamps advance), then the balance read fails.
        app._last_reconcile = app._last_pos_reconcile = clock[0]
        raise RuntimeError("balance read timed out")
    app._reconcile = broken
    app._last_reconcile = app._last_pos_reconcile = float("-inf")     # due now
    clock[0] += 1.2
    frame(books, clock)
    run(app, clock)                                   # the failing read
    assert "reconcile failed" in (app.decision.reason or ""), app.decision.reason
    app._reconcile = broken
    for _ in range(2):                                # before any read is due again: still held
        clock[0] += 0.1
        app._force_reconcile = False
        frame(books, clock)
        run(app, clock)
        assert "reconcile failed" in (app.decision.reason or ""), app.decision.reason
    app._reconcile = real
    clock[0] += 1.2
    frame(books, clock)
    run(app, clock)
    assert "reconcile failed" not in (app.decision.reason or "")


def test_a_refused_timed_flatten_retries_and_an_operator_pause_survives_it(tmp_path, monkeypatch):
    """Codex audit #17 (a refusal sends nothing, so retry) and #7 (PAUSE during a flatten)."""
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, flatten_at_s=90.0)
    clock[0] = app.window.end - 89.0
    app.flatten_result = {"refused": "orders still settling after the cancel; try again"}
    app._wd_flattened.add(app.window.slug)
    app._retry_refused_flatten(app.window, clock[0])
    assert app.window.slug not in app._wd_flattened          # free to try again
    app._wd_flattened.add(app.window.slug)
    app._retry_refused_flatten(app.window, clock[0] + 0.5)
    assert app.window.slug in app._wd_flattened              # spaced 1 s apart
    app._flatten_started_t = clock[0]
    app._operator_pause_t = clock[0] + 0.2                   # pressed while it was awaited
    assert app.manual_pause_set_during_flatten()


def test_maker_fence_counts_the_order_itself_against_the_window_loss_limit(tmp_path, monkeypatch):
    """Codex audit #20: $2.70 of window loss plus a 75c bid would pass K14's last look."""
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    from strategy.live.quoter import Want
    w = app.window
    app.p = replace(app.p, l_w_usd=3.0)
    app.q[SLUG] = 0.0
    app.window_fills[SLUG] = [Fill(t=clock[0], slug=SLUG, side="bid", price=0.5, qty=1.0,
                                   mid=None, cash=-2.70)]
    used = app.window_loss(SLUG)                         # 2.70 plus anything already resting
    assert 2.70 <= used < 3.0
    why = app._maker_fence(w, Want("bid", 0.75, 1.0), 0.0)
    assert why and why.startswith("window loss limit")
    room = round(3.0 - used - 0.01, 2)
    assert app._maker_fence(w, Want("bid", room, 1.0), 0.0) is None     # what still fits
