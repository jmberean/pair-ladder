"""Shared harness for the fault drills: a LiveApp driven end to end through fakes.

The fakes are copies of the ones in tests/unit/test_live_app.py (that file is not edited).
Differences: the venue answers for any window (its market documents are built from the
slug and the clock), it keeps positions per market, it records every create attempt
(including refused and failed ones), and it takes fault hooks: a create that is refused,
a create whose reply is lost after the venue placed it, and a function run just before a
named read (to put a fill between two reads of one reconciliation).

Nothing here touches the network. Time is an injected list (`Rig.clock`); the drills never
sleep for more than the loop's own 50 ms interval.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from risk.guard import Caps, Guard
from strategy.live.app import LiveApp
from strategy.live.params import LiveParams
from strategy.mvp_maker import EventLog
from venues.pm_us.books import VenueBooks
from venues.pm_us.client import ApiError, OrderStateUnknown
from venues.pm_us.markets import SLUG_PREFIX, slug_for
from venues.pm_us.orders import worst_case_cost
from venues.pm_us.venue_checks import parse_time

ASSET, HORIZON, STEP = "btc", "5m", 300
K = 90000.0
_K_MONEY = {"value": str(K), "currency": "USD"}  # the wire shape of priceToBeat (Dec 7)
BASE = 1795999800.0          # a 5 min window start (divisible by 300), Nov 29 2026, 10:10 UTC
CROSS_BODY = '{"message":"order would cross (participateDontInitiate)"}'


def iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f") + "000Z"


def window_start(now: float) -> float:
    return float(int(now) // STEP * STEP)


_SLUG_TIME = re.compile(r"-(\d{4})-(\d{2})-(\d{2})-(\d{2})(\d{2})z$")


def start_for(slug: str, around: float | None = None) -> float | None:
    """The window start a slug names (its own time, so any window is known to the venue)."""
    if not slug.startswith(SLUG_PREFIX[ASSET] + HORIZON + "-"):
        return None
    m = _SLUG_TIME.search(slug)
    if m is None:
        return None
    y, mo, d, hh, mm = (int(x) for x in m.groups())
    return datetime(y, mo, d, hh, mm, tzinfo=UTC).timestamp()


def window_doc(slug: str, start: float, *, up: bool | None = None, tick: float = 0.01,
               fee: float = 0.11) -> dict:
    m = {"slug": slug, "status": "MARKET_STATUS_OPEN", "orderPriceMinTickSize": tick,
         "minimumTradeQty": 0.01, "feeCoefficient": fee, "outcomes": ["Yes", "No"],
         "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                             "asset": {"symbol": ASSET}, "horizon": HORIZON,
                             "priceToBeat": _K_MONEY,
                             "windowStart": iso(start), "windowEnd": iso(start + STEP)}}
    if up is not None:
        m["status"] = "MARKET_STATUS_RESOLVED"
        m["outcomePrices"] = ["1", "0"] if up else ["0", "1"]
    return m


class FakeFeed:
    """Index and spot feed. Faults are set as attributes by the drills."""

    def __init__(self, clock):
        self.clock, self.level = clock, K * (1 + 7e-4)
        self.n_ret, self.var_ewma, self.books = 100, (0.7e-4) ** 2, {}
        self.stale_reason: str | None = None     # feed staleness to report (kill switch 1)
        self.shock_bp = 0.0                      # move over the shock window (spot shock)
        self.resid = [0.1, -0.1, 0.1]            # nowcast residuals of the last prints, bp
        self.s_e = 0.2

    @property
    def now_t(self):
        return self.clock[0]

    def staleness(self, now, a, b):
        return self.stale_reason

    def s_e_bp(self):
        return self.s_e

    def sigma(self, lo, hi):
        return 0.7e-4

    def move_bp(self, now, w):
        return self.shock_bp

    def i_hat(self):
        return self.level

    def print_at(self, t):
        return self.level if t <= self.clock[0] else None

    def mean_prints(self, last):
        return K

    def last_resid_bp(self, n):
        return list(self.resid)

    async def run(self):
        await asyncio.sleep(3600)


class FakeStream:
    """Market-data stream: the drills feed books directly, so only the subscriptions matter."""

    def __init__(self):
        self.subs = []

    async def add(self, kind, slugs):
        self.subs.append((kind, tuple(slugs)))

    async def run(self):
        await asyncio.sleep(3600)


class FakeVenue:
    """Open orders, positions, cash and market documents on the injected clock.

    Post-only against its own touch (`bid`, `ask`); good-till-date expiry on the clock;
    `convention` is the price a short intent carries. `calls` is the ordered list of
    requests the app made, for the order-of-operations checks."""

    def __init__(self, guard, clock, *, convention="yes", gtd_ok=True, post_only=True,
                 balance_reserves_resting=False):
        self.guard, self.clock = guard, clock
        self.convention, self.gtd_ok, self.post_only = convention, gtd_ok, post_only
        self.balance_reserves_resting = balance_reserves_resting
        self.orders: list[dict] = []          # resting at the venue
        self.docs: dict[str, dict] = {}       # order documents by id
        self.attempts: list[dict] = []        # every create request, refused or failed too
        self.created: list[dict] = []         # creates the venue accepted
        self.calls: list[str] = []            # ordered: create, open_orders, cancel_all, ...
        self.cancel_all_calls: list = []
        self.n = 0
        self.pos: dict[str, float] = {}
        self.cash = 35.0
        self.cash_lag: list[float] = []       # credits posted later (lag_cash / post_cash)
        self.lag_cash = False
        self.bid, self.ask = 0.74, 0.75
        self.unlisted: set[str] = set()
        self.resolved: dict[str, bool] = {}   # slug -> Up won
        self.rules_at: Callable[[float], tuple[float, float]] = lambda start: (0.01, 0.11)
        self.fail_create: Callable[[dict], None] | None = None   # raise to refuse a create
        self.reply_lost = False               # next create places the order, then times out
        self.hooks: dict[str, Callable[[], None]] = {}           # run once before a read
        self.rate_headroom: Callable[[], float] = lambda: 1.0
        self.reads = {"open_orders": 0, "positions": 0, "balances": 0, "order": 0}

    # ---- helpers ----------------------------------------------------------------------
    def _hook(self, name: str) -> None:
        fn = self.hooks.pop(name, None)
        if fn is not None:
            fn()

    def _expire(self):
        for o in list(self.orders):
            if o.get("gtt") is not None and self.clock[0] >= o["gtt"]:
                self.orders.remove(o)
                self.docs[o["id"]]["state"] = "ORDER_STATE_EXPIRED"

    def _up(self, intent, px):
        if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_LONG"):
            return px
        return px if self.convention == "yes" else round(1 - px, 2)

    def open_ids(self) -> list[str]:
        return [o["id"] for o in self.orders]

    def settle(self, slug: str, up_won: bool, *, lag: bool = True) -> None:
        """The market resolves: the position pays out and is closed on the venue."""
        self.resolved[slug] = up_won
        q = self.pos.pop(slug, 0.0)
        # a long pays 1 a contract if Up won; a short pays 1 a contract if it lost
        credit = q if (q > 0 and up_won) else (-q if (q < 0 and not up_won) else 0.0)
        if lag:
            self.cash_lag.append(credit)
        else:
            self.cash += credit

    def post_cash(self) -> None:
        """The venue posts the lagged cash movements."""
        self.cash += sum(self.cash_lag)
        self.cash_lag.clear()

    # ---- market data -----------------------------------------------------------------
    async def market(self, slug):
        if slug in self.unlisted:
            raise ApiError(404, '{"message":"not found"}', f"/v1/market/slug/{slug}")
        start = start_for(slug, self.clock[0])
        if start is None:
            raise ApiError(404, '{"message":"not found"}', f"/v1/market/slug/{slug}")
        tick, fee = self.rules_at(start)
        return window_doc(slug, start, up=self.resolved.get(slug), tick=tick, fee=fee)

    # ---- account ---------------------------------------------------------------------
    async def balances(self):
        self.reads["balances"] += 1
        self.calls.append("balances")
        self._hook("balances")
        bal = self.cash
        if self.balance_reserves_resting:
            bal -= sum(
                worst_case_cost(
                    o["intent"], float(o["price"]["value"]),
                    float(o.get("leavesQuantity", o.get("quantity", 0))), self.convention,
                )
                for o in self.orders
            )
        return [{"currency": "USD", "currentBalance": bal}]

    async def positions(self):
        self.reads["positions"] += 1
        self.calls.append("positions")
        self._hook("positions")
        return {s: {"netPositionDecimal": str(q)} for s, q in self.pos.items() if q}

    async def open_orders(self, slugs=None):
        self.reads["open_orders"] += 1
        self.calls.append("open_orders")
        self._hook("open_orders")
        self._expire()
        return [{k: v for k, v in o.items() if k != "gtt"} for o in self.orders
                if not slugs or o["marketSlug"] in slugs]

    async def order(self, oid):
        self.reads["order"] += 1
        self.calls.append("order")
        self._hook("order")
        self._expire()
        return dict(self.docs.get(oid, {}))

    # ---- orders ----------------------------------------------------------------------
    async def create(self, req):
        self.attempts.append(req)
        self.calls.append("create")
        self.guard.check(req)
        if self.fail_create is not None:
            self.fail_create(req)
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
        doc = {"id": oid, "state": "ORDER_STATE_NEW", "cumQuantity": "0", "tif": req["tif"]}
        if "goodTillTime" in req:
            doc["goodTillTime"] = req["goodTillTime"]
        self.docs[oid] = doc
        if crosses and self.post_only and req["participateDontInitiate"]:
            raise ApiError(400, CROSS_BODY, "/v1/orders")
        o = {"id": oid, "marketSlug": req["marketSlug"], "intent": intent,
             "price": dict(req["price"]), "quantity": qty, "leavesQuantity": qty,
             "postOnly": req["participateDontInitiate"], "tif": req["tif"], "gtt": gtt}
        self.orders.append(o)
        self.created.append(req)
        if self.reply_lost:
            self.reply_lost = False
            raise OrderStateUnknown(f"POST /v1/orders: read timed out (placed as {oid})")
        if crosses:
            self.fill(oid)
            return {"id": oid, "executions": [{"type": "EXECUTION_TYPE_FILL"}]}
        return {"id": oid}

    async def cancel(self, oid, slug):
        self.calls.append("cancel")
        self._cancel(oid)

    def _cancel(self, oid):
        if oid in self.docs and any(o["id"] == oid for o in self.orders):
            self.docs[oid]["state"] = "ORDER_STATE_CANCELED"
        self.orders = [o for o in self.orders if o["id"] != oid]

    async def cancel_all(self, slugs=None):
        self.calls.append("cancel_all")
        self.cancel_all_calls.append(slugs)
        ids = [o["id"] for o in self.orders if not slugs or o["marketSlug"] in slugs]
        for i in ids:
            self._cancel(i)
        return ids

    def fill(self, oid):
        """The venue fills one of our resting orders."""
        o = next(o for o in self.orders if o["id"] == oid)
        self.orders.remove(o)
        qty, intent, slug = float(o["quantity"]), o["intent"], o["marketSlug"]
        self.pos[slug] = self.pos.get(slug, 0.0) + (
            qty if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT") else -qty)
        up = self._up(intent, float(o["price"]["value"]))
        flow = {"ORDER_INTENT_BUY_LONG": -qty * up, "ORDER_INTENT_SELL_LONG": qty * up,
                "ORDER_INTENT_BUY_SHORT": -qty * (1 - up),
                "ORDER_INTENT_SELL_SHORT": qty * (1 - up)}[intent]
        if self.lag_cash:
            self.cash_lag.append(flow)
        else:
            self.cash += flow
        self.docs[oid].update(state="ORDER_STATE_FILLED", cumQuantity=str(qty))

    def partial(self, oid: str, qty: float) -> None:
        """The venue fills part of one of our resting orders; the rest stays open."""
        o = next(o for o in self.orders if o["id"] == oid)
        o["leavesQuantity"] = float(o["leavesQuantity"]) - qty
        self.cash += self._book(o, qty, +1)
        cum = float(o["quantity"]) - o["leavesQuantity"]
        self.docs[oid].update(state="ORDER_STATE_PARTIALLY_FILLED", cumQuantity=f"{cum:g}")

    def bust(self, oid: str, qty: float) -> None:
        """The venue takes `qty` of one of our fills back: the order's cumulative quantity falls,
        its leaves rise, and the position and cash reverse (kill switch 10)."""
        o = next(o for o in self.orders if o["id"] == oid)
        o["leavesQuantity"] = float(o["leavesQuantity"]) + qty
        self.cash += self._book(o, qty, -1)
        cum = float(o["quantity"]) - o["leavesQuantity"]
        self.docs[oid].update(cumQuantity=f"{cum:g}")

    def _book(self, o: dict, qty: float, sign: int) -> float:
        """Position change of `qty` filled (sign +1) or taken back (-1) on order `o`, applied
        here; returns the cash change for the caller to apply."""
        intent, slug = o["intent"], o["marketSlug"]
        self.pos[slug] = self.pos.get(slug, 0.0) + sign * (
            qty if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT") else -qty)
        up = self._up(intent, float(o["price"]["value"]))
        flow = {"ORDER_INTENT_BUY_LONG": -qty * up, "ORDER_INTENT_SELL_LONG": qty * up,
                "ORDER_INTENT_BUY_SHORT": -qty * (1 - up),
                "ORDER_INTENT_SELL_SHORT": qty * (1 - up)}[intent]
        return sign * flow


@dataclass
class Rig:
    clock: list
    venue: FakeVenue
    books: VenueBooks
    app: LiveApp
    guard: Guard
    feed: FakeFeed

    @property
    def now(self) -> float:
        return self.clock[0]

    def slug(self, t: float | None = None) -> str:
        return slug_for(ASSET, HORIZON, window_start(self.clock[0] if t is None else t))

    def frame(self, bid: float = 0.74, ask: float = 0.75, *, state="MARKET_STATE_OPEN",
              slug: str | None = None) -> None:
        self.books.on_frame(int(self.clock[0] * 1000), {"marketData": {
            "marketSlug": slug or self.slug(), "state": state,
            "bids": [{"px": {"value": f"{bid}"}, "qty": "300"}],
            "offers": [{"px": {"value": f"{ask}"}, "qty": "300"}]}})
        self.venue.bid, self.venue.ask = bid, ask

    def print_trade(self, slug: str | None = None) -> None:
        self.books.on_frame(int(self.clock[0] * 1000),
                            {"trade": {"marketSlug": slug or self.slug()}})

    def tick(self, n: int = 1) -> None:
        for _ in range(n):
            # the live loop runs the NTP check every clock_check_s, off the loop; a drill that
            # jumps the clock runs it here too, or the reading goes stale (kill switch 12, B8)
            if self.clock[0] - self.app._clock_at >= self.app.p.clock_check_s:
                self.probe()
            asyncio.run(self.app.tick(self.clock[0]))

    def advance(self, dt: float) -> None:
        self.clock[0] += dt

    def probe(self) -> None:
        asyncio.run(self.app.clock_check(self.clock[0]))

    def quote(self) -> None:
        """A fresh book, then one loop: the first reconcile runs and the quote goes up."""
        self.frame()
        self.tick()
        assert self.venue.orders, f"no quote: {self.app.decision.reason}"

    def switch(self, name: str) -> dict:
        return next(x for x in self.app.snapshot()["kill_switches"] if x["name"] == name)

    def breaker(self) -> dict:
        return self.app.snapshot()["breakers"][0]

    def assert_held(self, ticks: int = 3, step: float = 0.2, *, keep_book: bool = True) -> None:
        """Over `ticks` more loops nothing is sent and nothing rests."""
        sent = len(self.venue.attempts)
        for _ in range(ticks):
            self.advance(step)
            if keep_book:
                self.frame()
            self.tick()
        assert len(self.venue.attempts) == sent, \
            f"an order was sent while halted: {self.venue.attempts[sent:]}"
        assert self.venue.orders == [], f"quotes still resting while halted: {self.venue.orders}"


def build(tmp_path: Path, clock: list, *, params: LiveParams | None = None,
          loss_cap: float = 10.0, convention: str = "unverified", probe=None,
          probe_now: bool = True, checks: bool = False, anchor=None,
          environment: str = "live_us", **venue_kw) -> Rig:
    """A rig with the venue checks already done (GTC quotes, shorts off) when `checks=False`.
    `probe_now=False` leaves the app with no clock reading, as at a cold start."""
    caps = Caps(loss_cap, 5.0, 10.0, 4, (SLUG_PREFIX["btc"],), tmp_path / "KILL")
    guard = Guard(caps, convention)
    venue = FakeVenue(guard, clock, **venue_kw)
    books = VenueBooks()
    feed = FakeFeed(clock)
    p = params or LiveParams()
    if not checks:
        p = replace(p, require_gtd=False)
    app = LiveApp(venue, guard, p, convention, EventLog(tmp_path / "ev"),
                  feed, books, FakeStream(), clock_probe=probe or (lambda: (0.0, 0.1)),
                  anchor=anchor, environment=environment)

    async def sleep(dt):
        clock[0] += dt

    app._sleep = sleep
    rig = Rig(clock, venue, books, app, guard, feed)
    if probe_now:
        rig.probe()
    if not checks:
        app.gtd_checked = app.conv_checked = True
    return rig


@pytest.fixture
def rigs(tmp_path: Path, monkeypatch):
    """Factory for rigs on a fresh injected clock (start `at`, default BASE + 100).

    The factory patches time.time to that clock for the rest of the test."""
    def make(at: float = BASE + 100, **kw) -> Rig:
        clock = [at]
        monkeypatch.setattr(time, "time", lambda: clock[0])
        return build(tmp_path, clock, **kw)
    return make


@pytest.fixture
def rig(rigs) -> Rig:
    return rigs()
