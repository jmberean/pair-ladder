"""E3: a phantom maker at the back of the queue (plan_v2.md section 11).

E2 averages every maker's fills. We would join the queue last, behind faster makers
(some paid rebates), so our fills are not the average. This replays recorded books and
complete fills (Time & Sales with sides, census/us_sides.py) for one window and asks
which fills a 1-contract quote at the touch would really have got.

Model, per side (a bid buys Up, an ask sells Up):
  - Quote only inside the E2 target: |mid - 0.5| < max_abs_moneyness and more than
    min_seconds_left to the end. Otherwise cancel.
  - An order decided at a book frame rests from decision + latency_ms, at the touch
    price of that frame, behind everything displayed there (back of the queue).
  - A taker fill at our price eats the queue ahead first; what exceeds it fills us.
    A fill at a worse price than ours (traded through) fills us in full.
  - Displayed size at our level below our queue position means orders ahead were
    cancelled: the queue ahead shrinks to the displayed size. ASSUMPTION: cancels come
    from ahead of us only to that extent (conservative: no pro-rata gain).
  - If the touch moves away from our price, cancel and rejoin at the new touch after
    latency_ms (back of the queue again).
  - After a fill, rejoin after latency_ms. No inventory limit: every fill is kept to
    settlement, so per-contract P&L is comparable with E2.

Limits: book frames arrive about every 100 ms, so queue changes between frames are not
seen; the venue's matching of hidden or non-displayed size (if any) is not modelled.
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass

import numpy as np
import polars as pl

from census.stats import RatioStat, ratio_stat

EPS = 1e-9


@dataclass(frozen=True)
class SimParams:
    size: float = 1.0
    latency_ms: int = 250
    max_abs_moneyness: float = 0.30
    min_seconds_left: int = 15


@dataclass
class _Order:
    price: float
    active_ms: int        # rests from this time
    queue: float          # displayed size ahead of us
    filled: float = 0.0


@dataclass(frozen=True)
class SimFill:
    window_start: int
    ts_ns: int
    maker_buys_up: bool
    price: float
    qty: float


def _size_at(px: list[float], sz: list[float], price: float) -> float:
    for p, s in zip(px, sz, strict=False):
        if abs(p - price) < EPS:
            return s
    return 0.0


def simulate_window(books: pl.DataFrame, fills: pl.DataFrame, window_start: int,
                    window_end: int, p: SimParams) -> list[SimFill]:
    """books: server_ms, best_bid, best_ask, bid_px, bid_sz, ask_px, ask_sz (one window).
    fills: ts_ns, price, qty, taker_buys_up (one window, sided)."""
    bk = books.filter(pl.col("server_ms").is_not_null()).sort("server_ms")
    fl = fills.filter(pl.col("taker_buys_up").is_not_null()).sort("ts_ns")
    b_t = bk["server_ms"].to_list()
    b_rows = bk.select("best_bid", "best_ask", "bid_px", "bid_sz", "ask_px", "ask_sz").rows()
    events = [(t, 0, i) for i, t in enumerate(b_t)]
    events += [(int(ts) // 1_000_000, 1, i) for i, ts in enumerate(fl["ts_ns"].to_list())]
    events.sort()
    f_rows = fl.select("ts_ns", "price", "qty", "taker_buys_up").rows()
    out: list[SimFill] = []
    orders: dict[bool, _Order | None] = {True: None, False: None}  # True = bid
    pending: dict[bool, int | None] = {True: None, False: None}    # decision time
    end_ms = window_end * 1000

    def book_at(t_ms: int):
        i = bisect.bisect_right(b_t, t_ms) - 1
        return b_rows[i] if i >= 0 else None

    def quotable(t_ms: int, bb, ba) -> bool:
        if bb is None or ba is None or t_ms < window_start * 1000:
            return False
        if (end_ms - t_ms) / 1000 <= p.min_seconds_left:
            return False
        return abs((bb + ba) / 2 - 0.5) < p.max_abs_moneyness

    def place(side: bool, t_ms: int) -> None:
        """An order decided at t_ms rests from t_ms + latency at the then-touch."""
        b = book_at(t_ms + p.latency_ms)
        if b is None:
            return
        bb, ba, bpx, bsz, apx, asz = b
        if not quotable(t_ms + p.latency_ms, bb, ba):
            return
        price = bb if side else ba
        queue = _size_at(bpx, bsz, price) if side else _size_at(apx, asz, price)
        orders[side] = _Order(price, t_ms + p.latency_ms, queue)

    for t_ms, kind, i in events:
        # orders whose decision time + latency has passed become active
        for side in (True, False):
            if pending[side] is not None and t_ms >= pending[side] + p.latency_ms:
                place(side, pending[side])
                pending[side] = None
        if kind == 0:
            bb, ba, bpx, bsz, apx, asz = b_rows[i]
            ok = quotable(t_ms, bb, ba)
            for side in (True, False):
                o = orders[side]
                touch = bb if side else ba
                if o is not None and t_ms >= o.active_ms:
                    if not ok or touch is None or abs(touch - o.price) > EPS:
                        orders[side] = None          # touch moved or out of target
                    else:
                        shown = _size_at(bpx, bsz, o.price) if side else \
                            _size_at(apx, asz, o.price)
                        o.queue = min(o.queue, shown)
                if orders[side] is None and pending[side] is None and ok:
                    pending[side] = t_ms
        else:
            ts_ns, price, qty, taker_buys_up = f_rows[i]
            side = not taker_buys_up   # a taker buying Up hits asks (our sell side)
            o = orders[side]
            if o is None or t_ms < o.active_ms:
                continue
            # a bid (side True) is hit by sellers: a trade above our bid was at a better
            # bid than ours; a trade below it went through our level first
            not_ours = (price > o.price + EPS) if side else (price < o.price - EPS)
            if not_ours:
                continue
            through = (price < o.price - EPS) if side else (price > o.price + EPS)
            if through:
                got = p.size - o.filled
            else:
                left = qty - o.queue
                o.queue = max(0.0, o.queue - qty)
                got = min(max(left, 0.0), p.size - o.filled)
            if got > EPS:
                o.filled += got
                out.append(SimFill(window_start, ts_ns, side, o.price, got))
                if o.filled >= p.size - EPS:
                    orders[side] = None
                    pending[side] = t_ms
    return out


def fills_frame(fills: list[SimFill]) -> pl.DataFrame:
    return pl.DataFrame([f.__dict__ for f in fills], schema={
        "window_start": pl.Int64, "ts_ns": pl.Int64, "maker_buys_up": pl.Boolean,
        "price": pl.Float64, "qty": pl.Float64})


@dataclass
class E3Result:
    windows: int
    fills: int
    contracts: float
    edge: RatioStat
    per_window_contracts: float


def summarize(sim: pl.DataFrame, markets: pl.DataFrame, reps: int, seed: int) -> E3Result:
    """Maker P&L to settlement per simulated contract, bootstrapped over windows."""
    mk = markets.select("window_start", pay=pl.col("up_won").cast(pl.Float64))
    d = sim.join(mk, on="window_start", how="inner").with_columns(
        pnl=pl.when(pl.col("maker_buys_up")).then(pl.col("qty") * (pl.col("pay") - pl.col("price")))
        .otherwise(pl.col("qty") * (pl.col("price") - pl.col("pay"))))
    g = d.group_by("window_start").agg(P=pl.col("pnl").sum(), S=pl.col("qty").sum())
    full = mk.select("window_start").join(g, on="window_start", how="left").fill_null(0.0)
    st = ratio_stat(full["P"].to_numpy(), full["S"].to_numpy(), reps=reps,
                    rng=np.random.default_rng(seed))
    return E3Result(windows=mk.height, fills=d.height, contracts=float(d["qty"].sum()),
                    edge=st, per_window_contracts=float(d["qty"].sum()) / max(mk.height, 1))
