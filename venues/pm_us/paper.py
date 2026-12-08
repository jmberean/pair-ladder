"""Paper trading on Polymarket US: the live app's client with every order simulated.

`PaperClient` stands in for `UsClient` where strategy/live/app.py uses one. Market listing,
market by slug and books pass through to a real `UsClient` built without a signer (public
endpoints only). Orders, cancels, open orders, positions, balances and fills are simulated in
memory. No keyed request can be sent from here:

- PaperClient takes a public UsClient and refuses one that holds a signer.
- It holds no signer, key or credential. `pl us-paper` passes the Keychain key only to the
  markets WebSocket (MarketStream), as `pl us-record` does.
- Its only network calls are `markets`, `market` and `book`, which send no auth headers.

Venue model, in Up terms (venues/pm_us/orders.py):

- A bid (BUY_LONG, SELL_SHORT) buys Up; an ask (SELL_LONG, BUY_SHORT) sells Up. Venue prices
  of shorts follow the venue convention (`convention`, the paper venue's truth).
- A post-only order that would cross the venue book is refused with HTTP 400 and the text the
  app classifies as a post-only reject. Any other order takes liquidity at once at the resting
  prices and rests the remainder at its own price.
- The venue book the app sees is the recorded venue book plus our resting size, as the live
  venue shows our orders in its book. The recorded book itself never includes our paper orders.
- A resting order joins at the back of its price level: queue ahead is the displayed size at
  its price at the moment it is accepted.
- Prints (census/queue_sim.py rules). A print at our price consumes the queue ahead first;
  what exceeds it fills us. A print through our price fills us in full. A print away from our
  price does nothing.
- Size decreases at our level that prints do not explain (cancels or fills the prints did not
  show) are split pro rata between the orders ahead of us and behind us. ASSUMPTION: every
  cancel hits each order at the level in proportion to its size, so queue ahead scales by
  (1 - d / S0), S0 being the displayed size before the decrease and d the unexplained
  decrease. Increases join behind us. The live stream misses some fills, so an unexplained
  decrease may be a hidden fill: this model then gives us too little fill.
- A crossed venue book does not fill a resting order. Only prints do.
- A market that is not open (halt, close) cancels every resting order on it.
- A good-till-date order expires at its goodTillTime. Expiry is applied before any later print or
  book update, so no fill comes after it.
- Latency: `latency_ms` is the round trip of every simulated request. The venue acts at the
  midpoint and the reply returns after the rest. Cancels and creates race fills in that window.
  The default, 150 ms, is the E4 cancel-ack p95 that strategy/live/params.py documents
  (`our_reaction_p95_s`, New York); no order-create latency is recorded.
- Taker fees: us_taker_fee(theta, qty, price) per execution, net of the API rebate as
  strategy/live/cash.py books them. theta is the market's feeCoefficient, read from the market
  records this client returns (markets, market). A market whose record was never seen pays the
  `theta` argument instead, and its fills say so (theta_src "fallback"). Maker fills pay no fee.
- Settlement: the first time `market()` returns a RESOLVED record, resting orders on that market
  are cancelled and the net position pays 1 per winning contract (cash.py `payout`).
- Venue checks are not skipped. The good-till-date and short-convention checks
  (venues/pm_us/venue_checks.py) run as the app runs them, and this model answers them. They
  test the model, not the venue.
- Not simulated: `preview`, `activities`. The app does not call them.
- Market data is the recorded venue's. Times are the local receive clock of each frame.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from ledger.fees import us_taker_fee
from recorder.us_stream import parse_book, parse_trade, settlement_row
from strategy.live.cash import position_flow
from venues.pm_us.books import Book, VenueBooks
from venues.pm_us.client import ApiError, CallLog, CancelLaneLimiter, UsClient
from venues.pm_us.orders import up_price
from venues.pm_us.venue_checks import GTD, parse_time

EPS = 1e-9
MIN_QTY = 0.01                     # BTC Up/Down: minimum trade quantity (market metadata)
TICK = 0.01                        # BTC Up/Down: order price tick (market metadata)
OPEN = "MARKET_STATE_OPEN"
STATE_NEW = "ORDER_STATE_NEW"
STATE_PART = "ORDER_STATE_PARTIALLY_FILLED"
STATE_FILLED = "ORDER_STATE_FILLED"
STATE_CANCELED = "ORDER_STATE_CANCELED"
STATE_EXPIRED = "ORDER_STATE_EXPIRED"
BID_INTENTS = frozenset({"ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT"})    # buy Up
ASK_INTENTS = frozenset({"ORDER_INTENT_SELL_LONG", "ORDER_INTENT_BUY_SHORT"})    # sell Up
POST_ONLY_CROSS = ("post-only order would cross the book: participateDontInitiate orders "
                   "cannot take liquidity")
ALL_LEVELS = 1_000_000             # parse_book keeps every level; the app's view has depth 5

Sleep = Callable[[float], Awaitable[None]]


def _key(px: float) -> float:
    """Price key for levels and our orders: the four decimals every venue price has."""
    return round(px, 4)


def _fill_flow(intent: str, px: float, qty: float) -> float:
    """Cash change of a fill in USD. Mirrors strategy/live/cash.py `fill_flow` (a test pins it)."""
    if intent == "ORDER_INTENT_BUY_LONG":
        return -qty * px
    if intent == "ORDER_INTENT_SELL_LONG":
        return qty * px
    if intent == "ORDER_INTENT_BUY_SHORT":
        return -qty * (1.0 - px)
    if intent == "ORDER_INTENT_SELL_SHORT":
        return qty * (1.0 - px)
    raise ValueError(f"no cash flow for intent {intent!r}")


def _payout(net_q: float, up: float) -> float:
    """Settlement credit for a net Up position (negative = short). Mirrors cash.py `payout`."""
    if net_q > 0:
        return net_q * up
    if net_q < 0:
        return -net_q * (1.0 - up)
    return 0.0


def _dec(x: float) -> str:
    """A quantity as the venue's decimal strings carry it: full precision. `:g` kept six
    significant digits, so a fractional paper fill (position 2.0166233 shown as "2.01662")
    left a 3e-6 gap against our books and latched K9 (paper run 20261208T203005Z-46299)."""
    return format(float(x), ".15g")


@dataclass
class _Order:
    id: str
    slug: str
    intent: str
    side: str                # "bid" | "ask", on Up
    px: float                # Up price, _key()
    price_value: str         # venue price as sent (shorts carry the convention's price)
    qty: float               # open plus filled
    leaves: float
    tif: str
    good_till: float | None
    gtt: str | None          # goodTillTime as sent
    post_only: bool
    queue_ahead: float = 0.0
    cum: float = 0.0
    state: str = STATE_NEW


@dataclass
class _Market:
    bids: dict[float, float] = field(default_factory=dict)   # displayed, without our orders
    asks: dict[float, float] = field(default_factory=dict)
    state: str | None = None
    has_book: bool = False
    netted: dict[tuple[str, float], float] = field(default_factory=dict)  # prints since last frame


@dataclass(frozen=True)
class _Req:
    intent: str
    side: str
    up: float
    venue_px: float
    qty: float
    tif: str
    good_till: float | None
    gtt: str | None
    post_only: bool


class PaperClient:
    """A UsClient stand-in for paper trading. See the module docstring for the model."""

    def __init__(self, public: UsClient, guard_check: Callable[[dict], None] | None = None, *,
                 convention: str = "yes", latency_ms: float = 150.0, start_cash: float = 10.0,
                 theta: float = 0.0695, rebate: float = 0.70,
                 events: Callable[..., None] | None = None,
                 clock: Callable[[], float] = time.time,
                 sleep: Sleep = asyncio.sleep) -> None:
        if getattr(public, "signer", None) is not None:
            raise ValueError("PaperClient takes a public UsClient with no signer; the key goes "
                             "to the market stream only")
        if convention not in ("yes", "no"):
            raise ValueError(f"paper venue convention must be 'yes' or 'no', got {convention!r}")
        if latency_ms < 0:
            raise ValueError(f"latency_ms must be >= 0, got {latency_ms}")
        self._pub = public
        self._guard_check = guard_check
        self.convention = convention
        self.latency_s = latency_ms / 1000.0
        self.theta, self.rebate = theta, rebate
        self._fee_coef: dict[str, float] = {}     # market slug -> feeCoefficient, from records
        self._events = events
        self._clock = clock
        self._sleep = sleep
        self._limiter = CancelLaneLimiter(public.s.requests_per_second, public.s.cancel_reserve)
        self.log = CallLog()
        self._cash = float(start_cash)
        self._n = 0
        # Order ids carry a per-session tag: the paper ledger persists across runs, and ids
        # that restarted at paper-1 collided with earlier runs' fills (Dec 7 paper runs:
        # "fill paper-21:1 is recorded with other terms", the fill left unbooked).
        self._tag = uuid.uuid4().hex[:8]
        self._orders: dict[str, _Order] = {}      # every order this run
        self._open: dict[str, _Order] = {}        # resting now
        self._mkts: dict[str, _Market] = {}
        self._pos: dict[str, float] = {}          # net Up contracts per market
        self._settled: set[str] = set()
        self._listeners: list[Callable[[float, dict], None]] = []
        self.fills: list[dict] = []

    # ---- lifecycle and rate budget ---------------------------------------------------------

    async def __aenter__(self) -> PaperClient:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self._pub.__aexit__(*exc)

    def rate_headroom(self) -> float:
        """Same budget as UsClient: the simulated requests draw on it, so K8 reads the same."""
        return self._limiter.headroom()

    def rate_stats(self) -> dict[str, float | int]:
        lim = self._limiter
        return {"tokens": round(lim.tokens, 3), "capacity": lim.capacity,
                "reserve": round(lim.reserve_tokens, 3), "rate": lim.rate,
                "headroom": round(self.rate_headroom(), 4), "throttled": self.log.throttled,
                "deferred": lim.deferred, "cancels": lim.cancels}

    # ---- public reads (the only network calls; no auth headers) ----------------------------

    async def markets(self, **params: Any) -> list[dict]:
        out = await self._pub.markets(**params)
        for m in out:
            self._learn_fee(m)
        return out

    async def market(self, slug: str) -> dict:
        m = await self._pub.market(slug)
        self._learn_fee(m)
        self._maybe_settle(slug, m)
        return m

    def _learn_fee(self, record: Any) -> None:
        """Keep a market's feeCoefficient from its record: the taker fee of its fills (Dec 7 live:
        0.11 on BTC Up/Down, the value the venue charged)."""
        if not isinstance(record, dict) or record.get("slug") is None:
            return
        try:
            coef = float(record["feeCoefficient"])
        except (KeyError, TypeError, ValueError):
            return
        if math.isfinite(coef) and coef >= 0:
            self._fee_coef[str(record["slug"])] = coef

    def _theta_of(self, slug: str) -> tuple[float, str]:
        """The taker fee coefficient of `slug`, and where it came from."""
        if slug in self._fee_coef:
            return self._fee_coef[slug], "market"
        return self.theta, "fallback"

    async def book(self, slug: str) -> dict:
        return await self._pub.book(slug)

    # ---- simulated account and orders (no request leaves this process) ---------------------

    async def balances(self) -> list[dict]:
        return await self._round_trip("GET", "/v1/account/balances", self._venue_balances)

    async def positions(self, slug: str | None = None) -> dict[str, dict]:
        return await self._round_trip("GET", "/v1/portfolio/positions",
                                      lambda: self._venue_positions(slug))

    async def activities(self, slug: str | None = None, limit: int = 100) -> list[dict]:
        raise NotImplementedError("activities are not simulated in paper mode")

    async def open_orders(self, slugs: list[str] | None = None) -> list[dict]:
        return await self._round_trip("GET", "/v1/orders/open",
                                      lambda: self._venue_open_orders(slugs))

    async def order(self, order_id: str) -> dict:
        return await self._round_trip("GET", f"/v1/order/{order_id}",
                                      lambda: self._venue_order(order_id))

    async def preview(self, req: dict) -> dict:
        raise NotImplementedError("order preview is not simulated in paper mode")

    async def create(self, req: dict) -> dict:
        self._check(req)
        return await self._round_trip("POST", "/v1/orders", lambda: self._venue_create(req))

    async def modify(self, order_id: str, req: dict, intent: str) -> None:
        """Cancel-replace in place: same id, new price and open quantity, back of the queue."""
        self._check({**req, "intent": intent})
        await self._round_trip("POST", f"/v1/order/{order_id}/modify",
                               lambda: self._venue_modify(order_id, req))

    async def cancel(self, order_id: str, slug: str) -> None:
        await self._round_trip("POST", f"/v1/order/{order_id}/cancel",
                               lambda: self._venue_cancel(order_id, slug), cancel=True)

    async def cancel_all(self, slugs: list[str] | None = None) -> list[str]:
        return await self._round_trip("POST", "/v1/orders/open/cancel",
                                      lambda: self._venue_cancel_all(slugs), cancel=True)

    def private_stream(self) -> PaperPrivateStream:
        """Stands in for PrivateStream, with the simulator's messages."""
        return PaperPrivateStream(self)

    def _check(self, req: dict) -> None:
        if self._guard_check is None:
            raise RuntimeError("no pre-trade guard configured; refusing to send an order")
        self._guard_check(req)

    async def _round_trip(self, method: str, path: str, act: Callable[[], Any], *,
                          cancel: bool = False) -> Any:
        """Pace a simulated request as the real client does (shared budget, cancel lane), then
        apply it at the venue's time: after half the round trip, and reply after the rest."""
        t0 = time.perf_counter()
        await self._limiter.acquire(cancel=cancel)
        half = self.latency_s / 2
        if half > 0:
            await self._sleep(half)
        out: Any = None
        err: ApiError | None = None
        try:
            out = act()
        except ApiError as e:
            err = e
        if half > 0:
            await self._sleep(half)
        self.log.add(method, path, err.status if err else 200, (time.perf_counter() - t0) * 1000)
        if err is not None:
            raise err
        return out

    def _reject(self, status: int, text: str, path: str) -> ApiError:
        return ApiError(status, json.dumps({"message": text}), path)

    # ---- venue side: each runs at the venue's time, with the state of that time ------------

    def _venue_balances(self) -> list[dict]:
        self._advance(self._clock())
        return [{"currency": "USD", "currentBalance": f"{self._cash:.6f}"}]

    def _venue_positions(self, slug: str | None) -> dict[str, dict]:
        self._advance(self._clock())
        out: dict[str, dict] = {}
        for s, q in self._pos.items():
            if slug is not None and s != slug:
                continue
            settled = s in self._settled
            if abs(q) < EPS and not settled:
                continue
            out[s] = {"marketSlug": s, "netPosition": _dec(q), "netPositionDecimal": _dec(q),
                      "expired": settled}
        return out

    def _venue_open_orders(self, slugs: list[str] | None) -> list[dict]:
        self._advance(self._clock())
        return [self._view(o) for o in self._open.values() if not slugs or o.slug in slugs]

    def _venue_order(self, order_id: str) -> dict:
        self._advance(self._clock())
        o = self._orders.get(order_id)
        if o is None:
            raise self._reject(404, f"order {order_id} not found", f"/v1/order/{order_id}")
        return self._view(o)

    def _venue_create(self, req: dict) -> dict:
        now = self._clock()
        self._advance(now)
        r = self._parse(req, now, "/v1/orders")
        m = self._market_for(req["marketSlug"], "/v1/orders")
        if r.post_only and self._crosses(m, r.side, r.up):
            raise self._reject(400, POST_ONLY_CROSS, "/v1/orders")
        self._n += 1
        o = _Order(id=f"paper-{self._tag}-{self._n}", slug=req["marketSlug"], intent=r.intent,
                   side=r.side,
                   px=_key(r.up), price_value=f"{r.venue_px:.2f}", qty=r.qty, leaves=r.qty,
                   tif=r.tif, good_till=r.good_till, gtt=r.gtt, post_only=r.post_only)
        self._orders[o.id] = o
        execs = [] if r.post_only else self._take(o, m, now)
        if o.leaves > EPS:
            self._rest(o, m, now)
        return {"id": o.id, **({"executions": execs} if execs else {})}

    def _venue_modify(self, order_id: str, req: dict) -> None:
        path = f"/v1/order/{order_id}/modify"
        now = self._clock()
        self._advance(now)
        o = self._open.get(order_id)
        if o is None:
            raise self._reject(404, f"order {order_id} is not open", path)
        if req.get("intent", o.intent) != o.intent or req.get("marketSlug", o.slug) != o.slug:
            raise self._reject(400, "modify cannot change the market or the intent", path)
        r = self._parse(req, now, path)
        m = self._market_for(o.slug, path)
        if r.post_only and self._crosses(m, r.side, r.up):
            raise self._reject(400, POST_ONLY_CROSS, path)
        self._open.pop(o.id, None)
        o.px, o.price_value = _key(r.up), f"{r.venue_px:.2f}"
        o.leaves, o.qty = r.qty, o.cum + r.qty
        o.tif, o.good_till, o.gtt, o.post_only = r.tif, r.good_till, r.gtt, r.post_only
        if not r.post_only:
            self._take(o, m, now)
        if o.leaves > EPS:
            self._rest(o, m, now)

    def _venue_cancel(self, order_id: str, slug: str) -> None:
        now = self._clock()
        self._advance(now)
        o = self._open.get(order_id)
        if o is None or o.slug != slug:
            raise self._reject(404, f"order {order_id} is not open",
                               f"/v1/order/{order_id}/cancel")
        self._close(o, STATE_CANCELED, now)
        self._log("paper_cancel", order=o.id, slug=o.slug, side=o.side, px=o.px,
                  left=round(o.leaves, 6), why="requested")

    def _venue_cancel_all(self, slugs: list[str] | None) -> list[str]:
        now = self._clock()
        self._advance(now)
        ids = [o.id for o in self._open.values() if not slugs or o.slug in slugs]
        for i in ids:
            o = self._open.get(i)
            if o is not None:
                self._close(o, STATE_CANCELED, now)
                self._log("paper_cancel", order=o.id, slug=o.slug, side=o.side, px=o.px,
                          left=round(o.leaves, 6), why="cancel_all")
        return ids

    # ---- order rules -----------------------------------------------------------------------

    def _parse(self, req: dict, now: float, path: str) -> _Req:
        intent = req.get("intent")
        if intent not in BID_INTENTS | ASK_INTENTS:
            raise self._reject(400, f"unknown intent {intent!r}", path)
        try:
            venue_px = float(req["price"]["value"])
            qty = float(req["quantity"])
        except (KeyError, TypeError, ValueError) as e:
            raise self._reject(400, f"malformed order: {e!r}", path) from e
        if qty < MIN_QTY - EPS:
            raise self._reject(400, f"quantity below the {MIN_QTY:g} minimum", path)
        if not 0.01 - EPS <= venue_px <= 0.99 + EPS or \
                abs(venue_px / TICK - round(venue_px / TICK)) > 1e-6:
            raise self._reject(400, "price must be a tick between 0.01 and 0.99", path)
        tif = req.get("tif", "TIME_IN_FORCE_GOOD_TILL_CANCEL")
        good_till, gtt = None, None
        if tif == GTD:
            gtt = req.get("goodTillTime")
            good_till = parse_time(gtt)
            if good_till is None or good_till <= now:
                raise self._reject(400, "goodTillTime must be a future time", path)
        return _Req(intent=intent, side="bid" if intent in BID_INTENTS else "ask",
                    up=_key(up_price(intent, venue_px, self.convention)), venue_px=venue_px,
                    qty=qty, tif=tif, good_till=good_till, gtt=gtt,
                    post_only=bool(req.get("participateDontInitiate")))

    def _market_for(self, slug: str, path: str) -> _Market:
        m = self._mkts.get(slug)
        if m is None or not m.has_book:
            raise self._reject(400, f"no venue book for {slug} yet", path)
        if m.state is not None and m.state != OPEN:
            raise self._reject(400, f"market {slug} is {m.state}, not open", path)
        return m

    @staticmethod
    def _crosses(m: _Market, side: str, up: float) -> bool:
        if side == "bid":
            return bool(m.asks) and up >= min(m.asks) - EPS
        return bool(m.bids) and up <= max(m.bids) + EPS

    def _take(self, o: _Order, m: _Market, now: float) -> list[dict]:
        """Execute a taker order against the recorded book at the resting prices."""
        if o.side == "bid":
            book = m.asks
            levels = sorted(p for p in book if p <= o.px + EPS)
        else:
            book = m.bids
            levels = sorted((p for p in book if p >= o.px - EPS), reverse=True)
        execs: list[dict] = []
        for p in levels:
            if o.leaves <= EPS:
                break
            take = min(o.leaves, book[p])
            book[p] -= take                       # our copy only; the next frame replaces it
            if book[p] <= EPS:
                del book[p]
            self._fill(o, take, p, now, taker=True)
            execs.append({"type": "EXECUTION_TYPE_FILL",
                          "price": {"value": f"{p:.2f}", "currency": "USD"}, "quantity": take})
        return execs

    def _rest(self, o: _Order, m: _Market, now: float) -> None:
        """Join the back of the queue at our price: queue ahead is what is displayed there,
        less the prints since the last frame (the next frame would show them, and nets them)."""
        level = m.bids if o.side == "bid" else m.asks
        o.queue_ahead = max(0.0, level.get(o.px, 0.0) - m.netted.get((o.side, o.px), 0.0))
        o.state = STATE_PART if o.cum > EPS else STATE_NEW
        self._open[o.id] = o
        self._log("paper_queue", order=o.id, slug=o.slug, side=o.side, px=o.px,
                  qty=round(o.leaves, 6), ahead=round(o.queue_ahead, 6))
        self._emit(now, {"order": self._view(o)})

    def _fill(self, o: _Order, qty: float, px: float, now: float, *, taker: bool) -> None:
        o.leaves -= qty
        o.cum += qty
        # the venue nets opposite positions: a buy while short releases margin (Dec 7 live)
        flow = position_flow(self._pos.get(o.slug, 0.0), o.side, px, qty)
        self._cash += flow
        fee = 0.0
        theta_src = None
        if taker:
            theta, theta_src = self._theta_of(o.slug)
            gross = float(us_taker_fee(f"{theta}", f"{qty}", f"{px:.2f}"))
            fee = gross * (1.0 - self.rebate)     # net of the rebate, as strategy/live/cash.py
            self._cash -= fee
        self._pos[o.slug] = self._pos.get(o.slug, 0.0) + (qty if o.side == "bid" else -qty)
        row = {"t": now, "order": o.id, "slug": o.slug, "intent": o.intent, "side": o.side,
               "px": px, "qty": qty, "taker": taker, "fee": round(fee, 6),
               "theta_src": theta_src, "cash": round(flow, 6),
               "queue_ahead": round(o.queue_ahead, 6)}
        self.fills.append(row)
        if o.leaves <= EPS:
            o.leaves = 0.0
            self._close(o, STATE_FILLED, now)
        else:
            o.state = STATE_PART
            self._emit(now, {"order": self._view(o)})
        self._emit(now, {"execution": {"orderId": o.id, "marketSlug": o.slug,
                                       "type": "EXECUTION_TYPE_FILL",
                                       "price": {"value": f"{px:.2f}", "currency": "USD"},
                                       "quantity": qty}})
        self._log("paper_fill", order=o.id, slug=o.slug, side=o.side, px=px, qty=qty,
                  taker=taker, fee=round(fee, 6), theta_src=theta_src,
                  left=round(o.leaves, 6))

    def _close(self, o: _Order, state: str, now: float) -> None:
        o.state = state
        self._open.pop(o.id, None)
        self._emit(now, {"order": self._view(o)})

    def _advance(self, now: float) -> None:
        """Venue events due by `now`: good-till-date expiries, in time order."""
        due = sorted((o for o in self._open.values()
                      if o.good_till is not None and o.good_till <= now), key=lambda o: o.good_till)
        for o in due:
            self._close(o, STATE_EXPIRED, o.good_till)
            self._log("paper_expire", order=o.id, slug=o.slug, side=o.side, px=o.px,
                      left=round(o.leaves, 6), at=o.good_till)

    @staticmethod
    def _view(o: _Order) -> dict:
        view = {"id": o.id, "marketSlug": o.slug, "intent": o.intent, "type": "ORDER_TYPE_LIMIT",
                "price": {"value": o.price_value, "currency": "USD"}, "quantity": o.qty,
                "leavesQuantity": o.leaves, "cumQuantity": _dec(o.cum), "state": o.state,
                "tif": o.tif, "participateDontInitiate": o.post_only}
        if o.gtt is not None:
            view["goodTillTime"] = o.gtt
        return view

    # ---- settlement ------------------------------------------------------------------------

    def _maybe_settle(self, slug: str, record: Any) -> None:
        """Pay the position once the official record is resolved (the first time it is seen)."""
        if not isinstance(record, dict) or record.get("status") != "MARKET_STATUS_RESOLVED":
            return
        if slug in self._settled:
            return
        now = self._clock()
        try:
            row = settlement_row(record, int(now * 1000))
        except (ValueError, KeyError, TypeError) as e:
            self._log("paper_settle_error", slug=slug, error=str(e)[:200])
            return
        if row is None:
            return
        self._settled.add(slug)
        for o in [o for o in self._open.values() if o.slug == slug]:
            self._close(o, STATE_CANCELED, now)
            self._log("paper_cancel", order=o.id, slug=slug, side=o.side, px=o.px,
                      left=round(o.leaves, 6), why="market resolved")
        q = self._pos.get(slug, 0.0)
        pay = _payout(q, 1.0 if row["up_won"] else 0.0)
        self._cash += pay
        self._emit(now, {"position": {"marketSlug": slug, "netPosition": _dec(q),
                                      "netPositionDecimal": _dec(q), "expired": True}})
        self._log("paper_settle", slug=slug, up_won=bool(row["up_won"]), net=q,
                  payout=round(pay, 6), cash=round(self._cash, 6))

    # ---- market data (fed by PaperBooks, or directly in tests) -----------------------------

    def on_frame(self, recv_ms: int, msg: dict) -> None:
        """A markets-stream message (deduplicated, as MarketStream delivers it)."""
        now = recv_ms / 1000.0
        self._advance(now)
        if "trade" in msg:
            row = parse_trade(msg, recv_ms)
            if row and row["slug"] and row["price"] is not None and row["qty"] \
                    and row["taker_buys_up"] is not None \
                    and "BUST" not in str(row.get("state") or "").upper():
                self._print(row["slug"], _key(row["price"]), float(row["qty"]),
                            bool(row["taker_buys_up"]), now)
        elif "marketData" in msg or "market_data" in msg:
            row = parse_book(msg, recv_ms, levels=ALL_LEVELS)
            if row is not None:
                self._book(row, now)

    def _book(self, row: dict, now: float) -> None:
        slug = row["slug"]
        m = self._mkts.setdefault(slug, _Market())
        bids = {_key(p): s for p, s in zip(row["bid_px"], row["bid_sz"], strict=True) if s > EPS}
        asks = {_key(p): s for p, s in zip(row["ask_px"], row["ask_sz"], strict=True) if s > EPS}
        m.state = row.get("state")
        if m.state is not None and m.state != OPEN:
            for o in [o for o in self._open.values() if o.slug == slug]:
                self._close(o, STATE_CANCELED, now)
                self._log("paper_cancel", order=o.id, slug=slug, side=o.side, px=o.px,
                          left=round(o.leaves, 6), why=f"market {m.state}")
            m.bids, m.asks = bids, asks
            m.has_book, m.netted = True, {}
            return
        old_bids, old_asks = (m.bids, m.asks) if m.has_book else ({}, {})
        for o in [o for o in self._open.values() if o.slug == slug]:
            old = old_bids if o.side == "bid" else old_asks
            new = bids if o.side == "bid" else asks
            s0, s1 = old.get(o.px, 0.0), new.get(o.px, 0.0)
            if s0 > EPS and s1 < s0 - EPS:
                d = (s0 - s1) - m.netted.get((o.side, o.px), 0.0)
                if d > EPS:
                    o.queue_ahead *= max(0.0, 1.0 - d / s0)     # pro rata, see module docstring
            o.queue_ahead = min(o.queue_ahead, s1)
        m.bids, m.asks, m.has_book = bids, asks, True
        m.netted = {}

    def _print(self, slug: str, px: float, qty: float, taker_buys_up: bool, now: float) -> None:
        m = self._mkts.setdefault(slug, _Market())
        consumed = "ask" if taker_buys_up else "bid"     # a buying taker lifts asks
        m.netted[(consumed, px)] = m.netted.get((consumed, px), 0.0) + qty
        for o in [o for o in self._open.values() if o.slug == slug and o.side == consumed]:
            through = px > o.px + EPS if consumed == "ask" else px < o.px - EPS
            at = abs(px - o.px) <= EPS
            if through:
                take = o.leaves
            elif at:
                left = qty - o.queue_ahead
                o.queue_ahead = max(0.0, o.queue_ahead - qty)
                take = min(max(left, 0.0), o.leaves)
            else:
                continue
            if take > EPS:
                self._fill(o, take, o.px, now, taker=False)

    def overlay(self, slug: str, book: Book | None, depth: int) -> Book | None:
        """The venue book with our resting size added at our prices, as the live venue shows it."""
        if book is None:
            return None
        mine = [o for o in self._open.values() if o.slug == slug and o.leaves > EPS]
        if not mine:
            return book
        bids = {_key(p): q for p, q in book.bids}
        asks = {_key(p): q for p, q in book.asks}
        for o in mine:
            side = bids if o.side == "bid" else asks
            side[o.px] = side.get(o.px, 0.0) + o.leaves
        return Book(tuple(sorted(bids.items(), reverse=True))[:depth],
                    tuple(sorted(asks.items()))[:depth], book.recv)

    # ---- logs and events -------------------------------------------------------------------

    def _log(self, kind: str, **data: Any) -> None:
        if self._events is not None:
            self._events(kind, **data)

    def _emit(self, now: float, msg: dict) -> None:
        for fn in list(self._listeners):
            fn(now, msg)


class PaperBooks(VenueBooks):
    """VenueBooks that shows our resting paper orders in the book, as the live venue does.

    The app reads books through `get`; the stream feeds `on_frame`. Both also feed the paper
    client, so its fills see every market message.
    """

    def __init__(self, paper: PaperClient, depth: int = 5) -> None:
        super().__init__(depth)
        self._paper = paper

    def on_frame(self, recv_ms: int, msg: dict) -> None:
        super().on_frame(recv_ms, msg)
        self._paper.on_frame(recv_ms, msg)

    def get(self, slug: str) -> Book | None:
        return self._paper.overlay(slug, super().get(slug), self.depth)


class PaperPrivateStream:
    """Stands in for PrivateStream: the same dict messages, emitted by the simulator.

    The venue's private message format is VERIFY (venues/pm_us/ws.py), so these shapes follow
    the order, execution and position objects of the REST API, one key per event.
    """

    def __init__(self, paper: PaperClient) -> None:
        self._paper = paper
        self.messages: list[tuple[float, dict]] = []
        self.heartbeats = 0
        self.connected = asyncio.Event()
        self.error: str | None = None

    async def __aenter__(self) -> PaperPrivateStream:
        self._paper._listeners.append(self._on)
        self.connected.set()
        return self

    async def __aexit__(self, *exc: object) -> None:
        with contextlib.suppress(ValueError):
            self._paper._listeners.remove(self._on)

    def _on(self, t: float, msg: dict) -> None:
        self.messages.append((t, msg))

    def mentions(self, order_id: str) -> list[tuple[float, dict]]:
        return [(t, m) for t, m in self.messages if order_id in json.dumps(m)]
