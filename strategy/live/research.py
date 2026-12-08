"""Research streams for live runs: shadow quotes, competitors, regime and lag probes.

Nothing here sends or changes an order. The shadow book prices hypothetical quotes against
the live prints with the back-of-queue rule of census/queue_sim.simulate_window, written
online (one step per tick); tests/unit/test_pilot_capture.py checks the two agree on the same
sequence. Every shadow quote carries the blocking reason in force when it was placed, so the
edge of a rule (kill switch, blackout, breaker, throttle, limit, quote rule) is the edge of the
shadow fills it blocked.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from strategy.live import kpi

EPS = 1e-9
TOUCH = "touch"   # anchor name of the shadow quotes at the best bid and ask (audit P4)


def size_at(levels: Sequence[tuple[float, float]], px: float) -> float:
    for p, q in levels:
        if abs(p - px) < 1e-6:
            return q
    return 0.0


def quote_price(side: str, anchor: float, k: int, tick: float) -> float:
    """k ticks from the anchor, behind it: a bid below, an ask above, on the tick grid."""
    if side == "bid":
        px = math.floor((anchor - k * tick) / tick + 1e-9) * tick
    else:
        px = math.ceil((anchor + k * tick) / tick - 1e-9) * tick
    return round(min(max(px, tick), 1 - tick), 4)


def pennied(side: str, px: float, best_other: float | None) -> bool:
    """True when another order beats ours on our side (someone improved on our price)."""
    if best_other is None:
        return False
    return best_other > px + EPS if side == "bid" else best_other < px - EPS


def alone_at_price(
    side: str, px: float, levels: Sequence[tuple[float, float]], own_qty: float
) -> bool:
    """True when no other size shares our price level (we are alone at it)."""
    return size_at(levels, px) - own_qty <= EPS


@dataclass
class ShadowOrder:
    key: tuple
    sid: str
    slug: str
    side: str
    price: float
    end: float
    active: float
    blocked: str
    crossed: bool = False
    queue: float | None = None
    beyond: float = 0.0
    filled: dict[float, float] = field(default_factory=dict)


class ShadowBook:
    """Hypothetical ladder: per anchor (fair, reservation), side and offset (ticks), one order.

    The touch anchor (`touch=True`, on by default) is read from the book, not passed in: its
    bid sits at the best bid and its ask at the best ask. Offset 0 is at the touch, the other
    offsets lie behind it, as for the other anchors. A one-sided book gets no quote on the
    empty side, and a touch quote whose side empties ends.

    A slot is requoted when its price moves; the old episode ends and keeps its fills. Each
    episode is priced for every size in `sizes` at once: the fill for size s is
    min(s, volume that traded beyond the queue ahead), so one queue model serves all sizes.
    """

    def __init__(
        self,
        sizes: Sequence[float],
        *,
        offsets: Sequence[int] = (1, 2, 3),
        latency_s: float = 0.15,
        tick: float = 0.01,
        touch: bool = True,
    ) -> None:
        self.sizes = tuple(sorted({float(s) for s in sizes if s > 0}))
        self.offsets = tuple(offsets)
        self.touch = touch
        self.touch_offsets = tuple(sorted({0, *self.offsets}))
        self.latency_s, self.tick = latency_s, tick
        self.orders: dict[tuple, ShadowOrder] = {}
        self.fills: list[dict] = []
        self._pending: list[dict] = []
        self._seq = 0

    def step(
        self,
        now: float,
        slug: str,
        end: float,
        anchors: dict[str, float | None],
        book,
        blocked: str,
    ) -> None:
        """Requote the ladder for this tick. `blocked` is the reason we are not quoting now."""
        for key in [k for k, o in self.orders.items() if o.slug != slug]:
            del self.orders[key]
        if book is None:
            return
        for anchor, a in anchors.items():
            if a is None:
                continue
            for side in ("bid", "ask"):
                for k in self.offsets:
                    self._quote((anchor, side, k), side, quote_price(side, a, k, self.tick),
                                slug, end, now, blocked)
        if self.touch:
            for side in ("bid", "ask"):
                top = book.bid if side == "bid" else book.ask
                for k in self.touch_offsets:
                    key = (TOUCH, side, k)
                    if top is None:  # nothing on this side: no touch quote, the old one ends
                        self.orders.pop(key, None)
                    else:
                        self._quote(key, side, quote_price(side, top, k, self.tick),
                                    slug, end, now, blocked)
        for o in self.orders.values():
            if now < o.active:
                continue
            if o.side == "bid":
                o.crossed = book.ask is not None and o.price >= book.ask - EPS
            else:
                o.crossed = book.bid is not None and o.price <= book.bid + EPS
            if o.crossed:
                continue
            shown = size_at(book.bids if o.side == "bid" else book.asks, o.price)
            o.queue = shown if o.queue is None else min(o.queue, shown)

    def _quote(
        self, key: tuple, side: str, px: float, slug: str, end: float, now: float, blocked: str
    ) -> None:
        """Place the slot's order at `px`, unless the same price already rests for this window."""
        cur = self.orders.get(key)
        if cur is not None and abs(cur.price - px) < EPS and cur.slug == slug:
            return
        self._seq += 1
        self.orders[key] = ShadowOrder(
            key, f"sh{self._seq}", slug, side, px, end, now + self.latency_s, blocked
        )

    def on_print(
        self, slug: str, price: float, qty: float, taker_buys_up: bool | None, t: float
    ) -> None:
        """A venue print: fills the hypothetical orders it reaches (same rule as queue_sim)."""
        if taker_buys_up is None or qty <= 0:
            return
        for o in self.orders.values():
            if o.slug != slug or o.crossed or o.queue is None or t < o.active:
                continue
            if o.side == "bid":
                if taker_buys_up:  # a buyer lifts asks; only sellers hit bids
                    continue
                if price > o.price + EPS:  # traded above our bid: a better bid was there
                    continue
                through = price < o.price - EPS
            else:
                if not taker_buys_up:
                    continue
                if price < o.price - EPS:
                    continue
                through = price > o.price + EPS
            if through:
                o.beyond += qty
            else:
                left = qty - o.queue
                o.queue = max(0.0, o.queue - qty)
                o.beyond += max(left, 0.0)
            for size in self.sizes:
                got = min(size, o.beyond) - o.filled.get(size, 0.0)
                if got > EPS:
                    o.filled[size] = o.filled.get(size, 0.0) + got
                    self._record(o, size, got, t)

    def _record(self, o: ShadowOrder, size: float, qty: float, t: float) -> None:
        rec = {
            "kind": "shadow_fill",
            "sid": f"{o.sid}:{size:g}",
            "anchor": o.key[0],
            "side": o.side,
            "offset": o.key[2],
            "size": size,
            "qty": qty,
            "price": o.price,
            "t": t,
            "slug": o.slug,
            "end": o.end,
            "blocked": o.blocked,
            "marks": {},
        }
        self.fills.append(rec)
        self._pending.append(rec)

    def mark(
        self,
        now: float,
        book,
        mid_at: Callable[[str, float], tuple[float, float] | None] | None = None,
    ) -> list[tuple[dict, str]]:
        """Markouts at each horizon that has come due; returns (fill, horizon key) pairs.

        A historical lookup fixes the mark at t + h. Without a lookup, use the current book.
        If the selected source has no mid, record None once for that horizon."""
        fallback = book.mid if mid_at is None and book is not None else None
        out: list[tuple[dict, str]] = []
        still = []
        for f in self._pending:
            for h in kpi.HORIZONS:
                key = str(h)
                if key not in f["marks"] and now - f["t"] >= h:
                    mid = fallback
                    if mid_at is not None:
                        hit = mid_at(f["slug"], f["t"] + h)
                        mid = None if hit is None else hit[0]
                    f["marks"][key] = (
                        None if mid is None else round(kpi.mark_c(f["side"], f["price"], mid), 3)
                    )
                    out.append((f, key))
            if len(f["marks"]) < len(kpi.HORIZONS) + 1:
                still.append(f)
        self._pending = still
        return out

    def settle(self, slug: str, up_won: bool) -> list[dict]:
        """Settlement marks for a window's shadow fills; the window's orders end."""
        up = 1.0 if up_won else 0.0
        done = []
        for f in list(self._pending):
            if f["slug"] == slug:
                f["marks"]["settle"] = round(kpi.mark_c(f["side"], f["price"], up), 3)
                done.append(f)
        self._pending = [f for f in self._pending if f["slug"] != slug]
        for key in [k for k, o in self.orders.items() if o.slug == slug]:
            del self.orders[key]
        return done


class Competition:
    """How the rest of the book treats our quotes: pennies, shared touch, requote speed."""

    def __init__(self) -> None:
        self.quote_ticks = 0
        self.pennied_ticks = 0
        self.alone_ticks = 0
        self.shared_ticks = 0
        self.pen_after_ms: list[float] = []
        self.requote_ms: list[float] = []
        self.spot_moves = 0
        self.touch_changes = 0
        self.levels: list[tuple[int, int]] = []
        self._first_pen: set[str] = set()
        self._touch: tuple | None = None
        self._spot_open: float | None = None

    def spot_move(self, now: float) -> None:
        """A spot move (the caller's threshold). Its requote is timed at the next touch change."""
        if self._spot_open is None:
            self._spot_open = now
            self.spot_moves += 1

    def observe(
        self, now: float, book, own: Sequence[tuple[str, str, float, float, float]]
    ) -> list[dict]:
        """own: (order id, side, price, resting qty, placed time) for our resting quotes."""
        events: list[dict] = []
        if book is None:
            return events
        bsz = size_at(book.bids, book.bid) if book.bid is not None else 0.0
        asz = size_at(book.asks, book.ask) if book.ask is not None else 0.0
        touch = (book.bid, book.ask, bsz, asz)
        if self._touch is not None and touch != self._touch:
            if touch[:2] != self._touch[:2] and self._spot_open is not None:
                self.requote_ms.append((now - self._spot_open) * 1000)
                self._spot_open = None
            self.touch_changes += 1
        self._touch = touch
        self.levels.append((len(book.bids), len(book.asks)))
        del self.levels[:-3600]
        for oid, side, px, leaves, placed in own:
            if leaves <= EPS:
                continue
            self.quote_ticks += 1
            levels = book.bids if side == "bid" else book.asks
            if alone_at_price(side, px, levels, leaves):
                self.alone_ticks += 1
            else:
                self.shared_ticks += 1
            best_other = book.best_excluding(side, {round(px, 2): leaves})
            if pennied(side, px, best_other):
                self.pennied_ticks += 1
                if oid not in self._first_pen:
                    self._first_pen.add(oid)
                    ms = (now - placed) * 1000
                    self.pen_after_ms.append(ms)
                    events.append(
                        {
                            "kind": "penny",
                            "order": oid,
                            "side": side,
                            "price": px,
                            "better": best_other,
                            "ms_after_place": round(ms, 1),
                        }
                    )
        return events

    def summary(self) -> dict:
        q = self.quote_ticks
        return {
            "quote_ticks": q,
            "pennied_share": self.pennied_ticks / q if q else None,
            "alone_share": self.alone_ticks / q if q else None,
            "pen_after_ms_p50": kpi.pctl(self.pen_after_ms, 0.5),
            "requote_ms_p50": kpi.pctl(self.requote_ms, 0.5),
            "requote_ms_p95": kpi.pctl(self.requote_ms, 0.95),
            "spot_moves": self.spot_moves,
            "requotes_seen": len(self.requote_ms),
            "touch_changes": self.touch_changes,
            "levels_bid_p50": kpi.pctl([float(a) for a, _ in self.levels], 0.5),
            "levels_ask_p50": kpi.pctl([float(b) for _, b in self.levels], 0.5),
        }


class Regime:
    """Per-window market conditions: prints, volume, spread and depth (plan 7.9)."""

    def __init__(self) -> None:
        self.prints = 0
        self.qty = 0.0
        self.notional = 0.0
        self.spreads_c: list[float] = []
        self.depths: list[float] = []

    def on_print(self, price: float, qty: float) -> None:
        self.prints += 1
        self.qty += qty
        self.notional += price * qty

    def on_book(self, book) -> None:
        if book is None or book.bid is None or book.ask is None:
            return
        self.spreads_c.append(100.0 * (book.ask - book.bid))
        self.depths.append(sum(q for _, q in book.bids) + sum(q for _, q in book.asks))
        del self.spreads_c[:-20000]
        del self.depths[:-20000]

    def row(self, realized_vol_bp: float | None) -> dict:
        return {
            "prints": self.prints,
            "volume_contracts": round(self.qty, 4),
            "notional_usd": round(self.notional, 4),
            "spread_c_mean": _mean(self.spreads_c),
            "depth_contracts_mean": _mean(self.depths),
            "realized_vol_bp": realized_vol_bp,
        }


def _mean(xs: Sequence[float]) -> float | None:
    return sum(xs) / len(xs) if xs else None


class LagProbe:
    """Event-loop sleep drift and WS arrival lag (transactTime to receipt), per minute."""

    def __init__(self) -> None:
        self.loop_ms: list[float] = []
        self.ws_ms: list[float] = []

    def drain(self) -> dict:
        out = {
            "loop_lag_ms_p50": kpi.pctl(self.loop_ms, 0.5),
            "loop_lag_ms_p99": kpi.pctl(self.loop_ms, 0.99),
            "loop_lag_ms_max": max(self.loop_ms, default=None),
            "n_loop": len(self.loop_ms),
            "ws_lag_ms_p50": kpi.pctl(self.ws_ms, 0.5),
            "ws_lag_ms_p99": kpi.pctl(self.ws_ms, 0.99),
            "ws_lag_ms_max": max(self.ws_ms, default=None),
            "n_ws": len(self.ws_ms),
        }
        self.loop_ms, self.ws_ms = [], []
        return out
