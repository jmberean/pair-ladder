"""$10 MVP maker loop on Polymarket US BTC Up/Down (plumbing test, not the strategy).

Each tick (default 1 s): reconcile balance, open orders and positions into the guard;
read the book; decide the quotes; cancel what no longer matches; place what is missing.
Quotes join the touch, post-only, `contracts` each. No fair value model: this proves
the order path, fills, settlement and the event log, nothing about edge.

Quoting stops near the window's end, in wide or one-sided books, when the book snapshot
is stale, and outside the configured moneyness band. On exit, error, kill
file or Ctrl-C, every open order in the market is cancelled. Every request, response,
decision and balance snapshot is appended to data/live_us/events_<UTC date>.jsonl.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from risk.guard import Guard, GuardError
from venues.pm_us.account import net_up, usd_cash
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient
from venues.pm_us.markets import (
    Window,
    book_age_s,
    current_window,
    top_of_book,
    updown_windows,
)
from venues.pm_us.orders import Quote, intent_for, order_request, up_price

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class MakerParams:
    asset: str
    horizon: str
    contracts: float
    min_seconds_left: float
    min_seconds_after_open: float
    requote_interval_s: float
    edge_ticks: int
    max_spread_ticks: int
    min_abs_moneyness: float
    max_abs_moneyness: float
    max_book_age_s: float

    @classmethod
    def from_config(cls, cfg: dict) -> MakerParams:
        return cls(**{k: cfg["maker"][k] for k in cls.__dataclass_fields__})


def desired_quotes(w: Window, now: float, bid: float | None, ask: float | None, q: float,
                   p: MakerParams, convention: str, max_pos: float,
                   book_age: float | None = 0.0) -> tuple[list[Quote], str]:
    """Quotes to have resting, in Up terms, and the reason when there are none.

    `book_age` is seconds since the book snapshot's transactTime; None (unknown) or older
    than `max_book_age_s` means no quotes.
    """
    if now - w.start < p.min_seconds_after_open:
        return [], "too early in window"
    if w.end - now < p.min_seconds_left:
        return [], "too close to window end"
    if book_age is None or book_age > p.max_book_age_s:
        return [], "stale book"
    if bid is None or ask is None:
        return [], "one-sided book"
    tick = w.tick
    if round((ask - bid) / tick) > p.max_spread_ticks:
        return [], "spread too wide"
    if not p.min_abs_moneyness <= abs((bid + ask) / 2 - 0.5) <= p.max_abs_moneyness:
        return [], "outside moneyness band"
    out = []
    b = round(bid - p.edge_ticks * tick, 2)
    a = round(ask + p.edge_ticks * tick, 2)
    if q + p.contracts <= max_pos and b >= 0.01:
        out.append(Quote(w.slug, "bid", b, p.contracts))
    ask_intent = intent_for("ask", q)
    if (q - p.contracts >= -max_pos and a <= 0.99
            and (ask_intent == "ORDER_INTENT_SELL_LONG" or convention in ("yes", "no"))):
        out.append(Quote(w.slug, "ask", a, min(p.contracts, q) if q > 0 else p.contracts))
    return out, "" if out else "inventory or convention limits"


def order_side_price(o: dict, convention: str) -> tuple[str, float] | None:
    """Up-terms side and price of a venue open order."""
    intent = o.get("intent", "")
    try:
        px = up_price(intent, float(o["price"]["value"]), convention)
    except Exception:
        return None
    side = "bid" if intent in ("ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_SHORT") else "ask"
    return side, round(px, 2)


def diff_orders(want: list[Quote], open_orders: list[dict], convention: str
                ) -> tuple[list[dict], list[Quote]]:
    """Orders to cancel and quotes to place so the book matches `want`."""
    keep: set[int] = set()
    cancel = []
    for o in open_orders:
        sp = order_side_price(o, convention)
        match = next((i for i, qt in enumerate(want)
                      if i not in keep and sp == (qt.side, round(qt.price_up, 2))), None)
        if match is None:
            cancel.append(o)
        else:
            keep.add(match)
    return cancel, [qt for i, qt in enumerate(want) if i not in keep]


class EventLog:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(parents=True, exist_ok=True)

    def __call__(self, kind: str, **data) -> None:
        now = time.time()
        day = datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%d")
        with (self.root / f"events_{day}.jsonl").open("a") as f:
            f.write(json.dumps({"t": now, "kind": kind, **data}, default=str) + "\n")


class Maker:
    def __init__(self, client: UsClient, guard: Guard, p: MakerParams, convention: str,
                 events: EventLog) -> None:
        self.c, self.g, self.p, self.conv, self.ev = client, guard, p, convention, events
        self.windows: list[Window] = []
        self.window: Window | None = None
        self.stats = {"ticks": 0, "placed": 0, "canceled": 0, "rejected": 0,
                      "guard_blocked": 0, "unknown_state": 0}

    async def _window(self, now: float) -> Window | None:
        w = current_window(self.windows, now)
        if w is None:
            ms = await self.c.markets(categories="crypto", active=True, closed=False)
            self.windows = updown_windows(ms, self.p.asset, self.p.horizon)
            w = current_window(self.windows, now)
        if w and (self.window is None or w.slug != self.window.slug):
            self.ev("window", slug=w.slug, start=w.start, end=w.end, tick=w.tick,
                    fee_coefficient=w.fee_coefficient)
            if self.window:
                await self._cancel_all(self.window.slug, "window rolled")
        self.window = w
        return w

    async def _cancel_all(self, slug: str, why: str) -> None:
        ids = await self.c.cancel_all([slug])
        self.stats["canceled"] += len(ids)
        self.ev("cancel_all", slug=slug, why=why, ids=ids)

    async def tick(self) -> None:
        now = time.time()
        w = await self._window(now)
        if w is None:
            self.ev("idle", why="no current window")
            return
        bal = await self.c.balances()
        oo = await self.c.open_orders([w.slug])
        pos = net_up(await self.c.positions())
        self.g.sync(usd_cash(bal), oo, pos)
        book = await self.c.book(w.slug)
        now = time.time()
        bid, ask = top_of_book(book)
        age = book_age_s(book, now)
        q = pos.get(w.slug, 0.0)
        want, why = desired_quotes(w, now, bid, ask, q, self.p, self.conv,
                                   self.g.caps.max_position_contracts, age)
        cancel, place = diff_orders(want, oo, self.conv)
        self.ev("tick", slug=w.slug, bid=bid, ask=ask, q=q, cash=usd_cash(bal),
                book_age=None if age is None else round(age, 3),
                loss_used=round(self.g.loss_used(), 4), open=len(oo),
                want=[(x.side, x.price_up, x.qty) for x in want], why=why,
                cancel=[o.get("id") for o in cancel], place=len(place))
        for o in cancel:
            try:
                await self.c.cancel(o["id"], w.slug)
                self.stats["canceled"] += 1
            except ApiError as e:  # already filled or gone; next reconcile shows it
                self.ev("cancel_error", id=o.get("id"), error=str(e))
        if cancel:
            oo = await self.c.open_orders([w.slug])
            self.g.sync(self.g.cash or usd_cash(bal), oo, pos)
        for qt in place:
            await self._place(qt, q)
        self.stats["ticks"] += 1

    async def _place(self, qt: Quote, q: float) -> None:
        req = order_request(qt, q, self.conv)
        t0 = time.perf_counter()
        try:
            r = await self.c.create(req)
        except GuardError as e:
            self.stats["guard_blocked"] += 1
            self.ev("guard_blocked", req=req, error=str(e))
            return
        except ApiError as e:
            self.stats["rejected"] += 1
            self.ev("rejected", req=req, status=e.status, body=e.body)
            return
        except OrderStateUnknown as e:
            self.stats["unknown_state"] += 1
            self.ev("unknown_state", req=req, error=str(e))
            raise  # stop; the finally block cancels and the operator reconciles
        self.stats["placed"] += 1
        self.ev("placed", req=req, ms=round((time.perf_counter() - t0) * 1000, 1),
                response=r)

    async def run(self, duration_s: float | None) -> dict:
        start = time.time()
        bal0 = usd_cash(await self.c.balances())
        self.ev("start", cash=bal0, params=self.p.__dict__, convention=self.conv)
        try:
            while duration_s is None or time.time() - start < duration_s:
                if reason := self.g.killed():
                    self.ev("killed", why=reason)
                    break
                t0 = time.monotonic()
                await self.tick()
                await asyncio.sleep(max(0.0, self.p.requote_interval_s
                                        - (time.monotonic() - t0)))
        finally:
            if self.window:
                try:
                    await self._cancel_all(self.window.slug, "shutdown")
                except Exception as e:  # last resort: say so loudly
                    log.error("CANCEL-ALL FAILED on shutdown: %r; cancel manually", e)
                    self.ev("cancel_all_failed", error=repr(e))
            bal1 = usd_cash(await self.c.balances())
            self.ev("stop", cash=bal1, stats=self.stats)
        return {"cash_start": bal0, "cash_end": bal1, **self.stats}
