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
from strategy.live.app import Fill, LiveApp, Order
from strategy.live.exits import net_fee_per_contract
from strategy.live.params import LiveParams
from strategy.live.quoter import Want
from strategy.mvp_maker import EventLog
from venues.pm_us.books import VenueBooks
from venues.pm_us.client import ApiError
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
        self.bid, self.ask = 0.74, 0.75
        self.lag_cash, self.cash_lag, self.unlisted = False, [], set()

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
        self._expire()
        return dict(self.docs.get(oid, {}))

    async def positions(self):
        self.positions_calls += 1
        return {SLUG: {"netPositionDecimal": str(self.pos)}} if self.pos else {}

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
        self.pos += qty if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT") \
            else -qty
        up = self._up(intent, float(o["price"]["value"]))
        flow = {"ORDER_INTENT_BUY_LONG": -qty * up, "ORDER_INTENT_SELL_LONG": qty * up,
                "ORDER_INTENT_BUY_SHORT": -qty * (1 - up),
                "ORDER_INTENT_SELL_SHORT": qty * (1 - up)}[intent]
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
                 - (f.qty * net_fee_per_contract(app.p.api_taker_theta, app.p.taker_rebate,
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
    # a private frame about our order with no fill (NEW, CANCELED): routine
    app.on_private_frame(clock[0], json.dumps({"order": {"id": oid, "cumQuantity": "0"}}))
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
    clock[0] += 1.1                          # routine reconcile before the frame: 404, dropped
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
    clock[0] += 1.1                          # positions show the fill first: K9 ghost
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
