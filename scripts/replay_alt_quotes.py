"""Would our alt quoting rule have made money on the recorded Polymarket US markets?

Replays the live app's rule (strategy/live/app.py _decide and _act) on recorded books, for one
product such as xrp-5m, eth-5m or xrp-1h. Research only: no network, no orders.

Reused from the live code, called as they are:
  - quoter.target_quotes (join the touch, skew r = p - inv_gamma q p(1 - p), q_max),
    quoter.keep_resting (theta, chase_touch), quoter.no_quote_reason (band with hysteresis,
    last seconds, late zone, one-sided book, too early), quoter.half_spread (h = 1 tick here);
  - risk.Risk.blocked_sides (worst-case window loss and terminal sd; the delta limit is off
    because delta is 0, see below);
  - params.LiveParams and its arm() (A/B windows); the merge of [live], [live_alt] and
    [live_<horizon>] is cli._asset_params, copied here (it lives in the CLI module).

Reimplemented, because they read app state or run on the live tick:
  - the venue jump and range pause (LiveApp._jump_pause), with the same history rules;
  - the fill pause, the per-side placement cooldown (min_requote_ms) and the cancels that
    follow from them (LiveApp._decide and _act);
  - the book staleness gates (VenueBooks.staleness: book age, and a print with no book update).

Not replayed (no alt spot or nowcast is recorded, so these inputs are missing):
  - the delta and latency rule and the delta-dollar limit (delta is passed as 0);
  - spot propagation of p_fair (p_fair is the venue mid) and the nowcast gate;
  - the spot staleness gates and the spot shock breaker;
  - exits: positions are held to settlement, as the 1 h plan says. With exit_min_qty = 5 in
    [live], the live 5 m config could take a taker exit at |q| = 5, which this replay does not.
  - timer expiries (fill pause, cooldown, jump pause) act at the next book frame or time mark,
    not on the live 50 ms tick.

Fill rule (scripts/r7_maker_postures.py, with the queue model of scripts/calibrate_fill_model.py):
an order is live 35 ms after its decision frame and its cancel lands 65 ms after the cancel
decision. Queue ahead is the displayed size at our price in the last open book frame at or
before the live time (0 for a new level). We fill on a print strictly through our price, or on
prints at our price whose summed quantity exceeds the queue ahead. --queue strict: the queue
ahead only falls by those prints. --queue half (default): it also falls by half of each drop in
displayed size at our price that T&S volume at that price does not explain. The lead calibrated
half on our Dec 7 live BTC 5m orders (reports/fill_model_calibration_20261207.json): strict
filled 0.79x the live fills, half 1.03x, and half's 30 s markout (-2.9c) is near the live one
(-3.5c). The calibration is BTC; applying it to alt books is an assumption. Others' cancels never
move us forward under strict, and only through the half credit under half. Prints: Time & Sales
(every fill, Up price, no side; trading day D covers (D-1 22:00, D 22:00] UTC) or the recorded
trade stream (--prints stream, optimistic).

Settlement: one contract per fill, P&L = side * (outcome - price) with side +1 for a bid (buy
Up) and -1 for an ask (sell Up). Markouts: side * (venue mid at fill + h - price) for h = 5 s
and 30 s. Intervals are window-clustered t (G - 1 df).

  uv run python scripts/replay_alt_quotes.py --product xrp-5m \
      --start 2026-12-06T22:00:00Z --end 2026-12-07T22:00:00Z [--horizon-params 1h] \
      [--prints tns|stream] [--queue strict|half] [--min-cover-s 600] [--trace 3] [--json PATH]

"reasons" in the output counts decision frames by the first failing check in the live order
(the venue jump pause runs before the moneyness band, so out-of-band frames can count there).
"""

from __future__ import annotations

import argparse
import json
import math
from bisect import bisect_left, bisect_right
from collections import Counter, deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats

from config import loader
from strategy.live.params import LiveParams
from strategy.live.quoter import half_spread, keep_resting, no_quote_reason, target_quotes
from strategy.live.risk import Risk
from venues.pm_us.books import Book

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "data" / "us"
LIVE_MS, CANCEL_MS = 35, 65          # scripts/r7_maker_postures.py
EPS = 1e-9
OPEN = "MARKET_STATE_OPEN"
SIDES = ("bid", "ask")
COVER_TOL_MS = 10_000                # books must reach within this of a window's start and cutoff
TOUCH_KEEP = 10                      # prints at our price kept per fill, for --trace


@dataclass
class Order:
    side: str
    price: float
    qty: float
    live_ms: int
    queue: float                     # queue ahead at the last book frame at or before live
    p_quote: float
    placed_ms: int
    dead_ms: int | None = None       # cancel lands here (None while not cancelled)
    filled_ms: int | None = None
    through: bool = False
    cum: float = 0.0                 # prints at our price since live
    touch: list = field(default_factory=list)   # those prints, for --trace
    trigger: tuple | None = None                # the print that filled us (ts, px, qty)
    qcur: float = 0.0                # queue ahead now (falls under --queue half)
    s_prev: float = 0.0              # displayed size at our level at the last frame
    vol: float = 0.0                 # T&S volume at our price since that frame


def _coarse(reason: str) -> str:
    return reason.split(" (")[0]


def _asof(t: np.ndarray, v: np.ndarray, q: float) -> float:
    if t.size == 0:
        return float("nan")
    i = int(np.searchsorted(t, q, side="right")) - 1
    return float(v[i]) if i >= 0 else float("nan")


def _level(book: Book, side: str, price: float) -> float:
    """Displayed size at our price in one frame; 0 if our price improves the best or the
    side is empty (calibrate_fill_model.level_size)."""
    if side == "bid":
        top = book.bid
        if top is None or top + EPS < price:
            return 0.0
        levels = book.bids
    else:
        top = book.ask
        if top is None or top - EPS > price:
            return 0.0
        levels = book.asks
    return next((q for px, q in levels if abs(px - price) < EPS), 0.0)


class Window:
    """One market window: the quoting rule over its book frames, with the fill rule on prints.

    Frames are (t_ms, is_open, Book) for the market's book updates, sorted; this window uses
    frames i0..i1-1. `advance(t)` consumes prints and frames up to t in time order (a print
    before a frame at the same ms), so the queue ahead tracks the book the way the calibration
    does. `decide(t, fi)` runs the rule at an event time with the last frame index known then
    (-1 for none). Fill rule: a print strictly through our price, or prints at our price beyond
    the queue ahead. `credit` is the share of each unexplained displayed-size drop at our price
    that moves the queue ahead forward: 0 for --queue strict, 0.5 for --queue half."""

    def __init__(self, slug: str, ws_ms: int, we_ms: int, tick: float, p: LiveParams,
                 ft: list[int], fopen: list[bool], fbook: list[Book], i0: int, i1: int,
                 pts: list[int], ppx: list[float], pqty: list[float], credit: float) -> None:
        self.slug, self.ws_ms, self.we_ms, self.tick, self.p = slug, ws_ms, we_ms, tick, p
        self.ft, self.fopen, self.fbook, self.i1 = ft, fopen, fbook, i1
        self.kf = i0
        self.pts, self.ppx, self.pqty = pts, ppx, pqty
        self.k = 0
        self.credit = credit
        self.q = 0.0
        self.slot: dict[str, Order | None] = {"bid": None, "ask": None}
        self.active: list[Order] = []
        self.last_fill: dict[str, int] = {}
        self.last_place: dict[str, int] = {}
        self.mid_hist: deque = deque(maxlen=2000)
        self.jump_until: float | None = None
        self.last_print: int | None = None
        self.risk = Risk(p)
        self.cutoff_ms = we_ms - int(round(p.stop_quoting_s * 1000))
        self.fills: list[Order] = []
        self.placements = 0
        self.cancels = 0
        self.max_abs_q = 0.0
        self.stale = 0
        self.reasons: Counter = Counter()

    # --- the tape: prints and frames in time order --------------------------------------

    def advance(self, t_ms: int) -> None:
        while True:
            tp = self.pts[self.k] if self.k < len(self.pts) and self.pts[self.k] <= t_ms else None
            tf = self.ft[self.kf] if self.kf < self.i1 and self.ft[self.kf] <= t_ms else None
            if tp is None and tf is None:
                break
            if tf is None or (tp is not None and tp <= tf):
                self._print(tp, self.ppx[self.k], self.pqty[self.k])
                self.k += 1
            else:
                self._frame(self.kf)
                self.kf += 1
        self.active = [o for o in self.active
                       if o.filled_ms is None and (o.dead_ms is None or o.dead_ms > t_ms)]

    def _frame(self, fi: int) -> None:
        if not self.fopen[fi]:
            return
        t = self.ft[fi]
        book = self.fbook[fi]
        for o in self.active:
            if o.filled_ms is not None or (o.dead_ms is not None and t >= o.dead_ms):
                continue
            s = _level(book, o.side, o.price)
            if t <= o.live_ms:
                # the queue ahead is the displayed size at the last frame at or before live
                o.queue = o.qcur = o.s_prev = s
                o.vol = 0.0
                continue
            if self.credit > 0 and o.s_prev - s > 0:
                unexplained = max(0.0, (o.s_prev - s) - o.vol)
                o.qcur = max(0.0, o.qcur - self.credit * unexplained)
            o.vol = 0.0
            o.s_prev = s

    def _print(self, ts: int, px: float, z: float) -> None:
        self.last_print = ts
        for o in self.active:
            if o.filled_ms is not None or (o.dead_ms is not None and ts >= o.dead_ms):
                continue
            at_p = abs(px - o.price) < EPS
            if ts >= o.live_ms:
                if (px < o.price - EPS) if o.side == "bid" else (px > o.price + EPS):
                    o.through = True
                    o.trigger = (ts, px, z)
                    self._fill(o, ts)
                    continue
                if at_p:
                    o.touch.append((ts, px, z))
                    o.cum += z
                    if o.cum > o.qcur + EPS:
                        o.trigger = (ts, px, z)
                        self._fill(o, ts)
                        continue
            if at_p:
                o.vol += z

    def _fill(self, o: Order, tp: int) -> None:
        o.filled_ms = tp
        self.fills.append(o)
        self.q += o.qty if o.side == "bid" else -o.qty
        self.max_abs_q = max(self.max_abs_q, abs(self.q))
        self.last_fill[o.side] = tp
        if self.slot[o.side] is o:
            self.slot[o.side] = None

    # --- orders ----------------------------------------------------------------------------

    def _place(self, side: str, price: float, t_ms: int, mid: float, book: Book) -> None:
        q = _level(book, side, price)
        o = Order(side=side, price=price, qty=self.p.size, live_ms=t_ms + LIVE_MS, queue=q,
                  p_quote=mid, placed_ms=t_ms, qcur=q, s_prev=q)
        self.slot[side] = o
        self.active.append(o)
        self.last_place[side] = t_ms
        self.placements += 1

    def _cancel(self, o: Order, t_ms: int) -> None:
        if o.dead_ms is None:
            o.dead_ms = t_ms + CANCEL_MS
            self.cancels += 1

    def _jump(self, now: float, book: Book) -> str | None:
        """LiveApp._jump_pause: both sides flat after a venue mid jump or range."""
        p = self.p
        if p.jump_pause_c <= 0 and p.range_pause_c <= 0:
            return None
        mid = book.mid
        hist = self.mid_hist
        if not hist or hist[-1][0] != book.recv:
            hist.append((book.recv, mid))
        keep = max(p.range_window_s, p.jump_window_ms / 1000) + 1.0
        while hist and hist[0][0] < book.recv - keep:
            hist.popleft()
        if p.jump_pause_c > 0:
            ref = next((m for t, m in reversed(hist)
                        if t <= book.recv - p.jump_window_ms / 1000), None)
            if ref is None and hist:
                ref = hist[0][1]
            if ref is not None and abs(mid - ref) * 100 >= p.jump_pause_c - 1e-9:
                self.jump_until = now + p.jump_pause_s
        if p.range_pause_c > 0:
            recent = [m for t, m in hist if t >= book.recv - p.range_window_s]
            if recent and (max(recent) - min(recent)) * 100 >= p.range_pause_c - 1e-9:
                self.jump_until = now + p.jump_pause_s
        if self.jump_until is not None and now < self.jump_until:
            return "venue jump pause"
        return None

    # --- the decision ----------------------------------------------------------------------

    def decide(self, t_ms: int, fi: int) -> None:
        self.advance(t_ms)
        for s in SIDES:
            o = self.slot[s]
            if o is not None and o.dead_ms is not None and o.dead_ms <= t_ms:
                self.slot[s] = None                      # the cancel has landed
        p = self.p
        now = t_ms / 1000.0
        book: Book | None = None
        if fi < 0:
            reason: str | None = "no venue book"
        else:
            book = self.fbook[fi]
            if not self.fopen[fi]:
                reason = "market not open"
            elif t_ms - self.ft[fi] > p.book_stale_s * 1000:
                reason = "venue book stale"
                self.stale += 1
            elif (self.last_print is not None and self.last_print > self.ft[fi]
                  and t_ms - self.last_print > p.print_without_book_s * 1000):
                reason = "trade print with no book update"
            elif book.mid is None:
                reason = "one-sided book"
            else:
                reason = None
        mid = book.mid if reason is None and book is not None else None
        if reason is None:
            reason = self._jump(now, book)
        h = half_spread(p, 0.0, 0.0)                     # c0 with no latency term: 1 tick
        if reason is None:
            reason = no_quote_reason(
                p, now=now, start=self.ws_ms / 1000, end=self.we_ms / 1000, p_fair=mid,
                mid=mid, delta_c_per_bp=0.0, sigma_bp=0.0, h=h, nowcast_ok=True,
                resting=any(o is not None for o in self.slot.values()))
        if reason is not None:
            self.reasons[_coarse(reason)] += 1
            for s in SIDES:
                o = self.slot[s]
                if o is not None:
                    self._cancel(o, t_ms)
            return
        self.reasons["quoting"] += 1
        assert book is not None and mid is not None
        wants, r = target_quotes(p, mid, h, self.q, book, {"bid": {}, "ask": {}}, self.tick)
        wanted = {w.side: w for w in wants}
        rb = self.slot["bid"].qty if self.slot["bid"] is not None else 0.0
        ra = self.slot["ask"].qty if self.slot["ask"] is not None else 0.0
        for s in self.risk.blocked_sides(self.q, mid, 0.0, resting_bid=rb, resting_ask=ra,
                                         size=p.size):
            wanted.pop(s, None)
        if p.fill_pause_s > 0:
            for s in SIDES:
                tf = self.last_fill.get(s)
                if tf is not None and now - tf / 1000.0 < p.fill_pause_s:
                    wanted.pop(s, None)
        for s in SIDES:
            o = self.slot[s]
            want = wanted.get(s)
            if o is not None and o.dead_ms is not None:
                continue                                 # cancel not yet landed: settling
            if o is not None:
                others = book.bid if s == "bid" else book.ask
                if not keep_resting(s, o.price, want.price if want is not None else None,
                                    p_fair=mid, p_at_quote=o.p_quote, r=r, h=h, theta=p.theta,
                                    others_best=others, throttled=False,
                                    chase_touch=p.chase_touch):
                    self._cancel(o, t_ms)
                continue
            if want is None:
                continue
            last = self.last_place.get(s)
            if p.min_requote_ms > 0 and last is not None and t_ms - last < p.min_requote_ms:
                continue
            self._place(s, want.price, t_ms, mid, book)

    def finish(self) -> None:
        """Orders still resting after the last event leave at the cutoff (there is always a
        cutoff event, so this is a backstop); then the tape runs to the window end, so a
        cancel in flight can still be filled."""
        for s in SIDES:
            o = self.slot[s]
            if o is not None and o.dead_ms is None:
                o.dead_ms = max(self.cutoff_ms, o.placed_ms) + CANCEL_MS
                self.cancels += 1
        self.advance(self.we_ms)


# --- parameters, data and the driver -------------------------------------------------------


def live_params(product: str, horizon_params: str | None) -> LiveParams:
    """cli._asset_params: [live], then [live_alt] for an alt coin, then [live_<horizon>]."""
    cfg = loader.load("live_us")
    asset, own_h = product.split("-", 1)
    live = dict(cfg.get("live", {}))
    if asset != "btc":
        live = {**live, **cfg.get("live_alt", {}), "asset": asset}
    h = horizon_params or own_h
    live = {**live, **cfg.get(f"live_{h}", {}), "horizon": h}
    return LiveParams.from_config({**cfg, "live": live})


def _ms(iso: str) -> int:
    dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp() * 1000)


def _levels(px, sz, best, best_sz, reverse: bool) -> tuple:
    if px is None:
        lv = [] if best is None else [(float(best), float(best_sz or 0.0))]
    else:
        lv = [(float(a), float(b)) for a, b in zip(px, sz or [], strict=False) if b and b > 0]
    return tuple(sorted(lv, key=lambda x: x[0], reverse=reverse))


def load_markets(product: str, start_ms: int | None, end_ms: int | None) -> pl.DataFrame:
    mk = (pl.read_parquet(str(DATA / product / "markets" / "*" / "*.parquet"))
          .select("slug", "window_start", "window_end", "up_won",
                  pl.col("tick").fill_null(0.01))
          .filter(pl.col("up_won").is_not_null())
          .unique("slug")
          .sort("window_start"))
    if start_ms is not None:
        mk = mk.filter(pl.col("window_start") * 1000 >= start_ms)
    if end_ms is not None:
        mk = mk.filter(pl.col("window_end") * 1000 <= end_ms)
    return mk


def load_books(product: str, slugs: list[str]) -> dict[str, tuple[list, list, list]]:
    """slug -> (frame times ms, open flags, Books), sorted, duplicate frames dropped."""
    bk = (pl.scan_parquet(str(DATA / product / "books" / "**" / "*.parquet"),
                          extra_columns="ignore", missing_columns="insert")
          .select("recv_ms", "slug", "state", "best_bid", "best_ask", "bid_size", "ask_size",
                  "bid_px", "bid_sz", "ask_px", "ask_sz")
          .filter(pl.col("slug").is_in(slugs))
          .collect()
          .unique(subset=["slug", "recv_ms"], keep="first", maintain_order=True)
          .sort(["slug", "recv_ms"]))
    out: dict[str, tuple[list, list, list]] = {}
    for key, g in bk.partition_by("slug", as_dict=True).items():
        slug = key[0] if isinstance(key, tuple) else key
        ft, fo, fb = [], [], []
        for recv, state, bb, ba, bs_, bsz, bpx, bsq, apx, asq in g.select(
                "recv_ms", "state", "best_bid", "best_ask", "bid_size", "ask_size",
                "bid_px", "bid_sz", "ask_px", "ask_sz").iter_rows():
            ft.append(int(recv))
            fo.append(state == OPEN)
            fb.append(Book(_levels(bpx, bsq, bb, bs_, True),
                           _levels(apx, asq, ba, bsz, False), recv / 1000.0))
        out[slug] = (ft, fo, fb)
    return out


def _day_span(day: str) -> tuple[int, int]:
    """T&S trading day D covers (D-1 22:00, D 22:00] UTC."""
    d = datetime.fromisoformat(day).replace(tzinfo=UTC)
    end = d.replace(hour=22)
    return int((end - timedelta(days=1)).timestamp() * 1000), int(end.timestamp() * 1000)


def load_prints(product: str, mode: str):
    """(slug -> (ts ms, price, qty) lists, coverage intervals or None for the stream)."""
    base = DATA / product
    if mode == "tns":
        files = sorted(base.glob("tns/date=*/*.parquet"))
        spans = sorted(_day_span(f.parent.name.removeprefix("date=")) for f in files)
        cover: list[tuple[int, int]] = []
        for a, b in spans:
            if cover and a <= cover[-1][1]:
                cover[-1] = (cover[-1][0], max(cover[-1][1], b))
            else:
                cover.append((a, b))
        pr = (pl.scan_parquet(str(base / "tns" / "**" / "*.parquet"))
              .select((pl.col("ts_ns") // 1_000_000).alias("ts"), "slug", "price", "qty")
              .collect())
    else:
        cover = None
        pr = (pl.scan_parquet(str(base / "trades" / "**" / "*.parquet"),
                              extra_columns="ignore", missing_columns="insert")
              .select(pl.col("trade_ms").alias("ts"), "trade_id", "slug", "price", "qty")
              .collect()
              .unique(subset=["slug", "trade_id", "ts"], keep="first"))
    pr = pr.sort(["slug", "ts"])
    out = {}
    for key, g in pr.partition_by("slug", as_dict=True).items():
        slug = key[0] if isinstance(key, tuple) else key
        out[slug] = (g["ts"].to_list(), g["price"].to_list(), g["qty"].to_list())
    return out, cover


def _covered(cover, a: int, b: int) -> bool:
    return any(lo <= a and b <= hi for lo, hi in cover)


def window_events(ft, ws: int, we: int, cutoff: int, p: LiveParams, i0: int, i1: int):
    """Event times for one window, sorted: frames, time marks (window open, the minimum
    time after open, the cutoff and the late zone, each made strict), and the moment a carried
    book goes stale (its age passes book_stale_s with no new frame)."""
    ev = [(ft[i], 0, i) for i in range(i0, i1)]
    marks = [ws, ws + int(p.min_seconds_after_open * 1000) + 1, cutoff + 1,
             we - int(p.late_zone_s * 1000) + 1]
    for m in marks:
        if ws <= m < we:
            ev.append((m, 1, bisect_right(ft, m) - 1))
    stale = int(p.book_stale_s * 1000) + 1
    for i in range(max(i0 - 1, 0), i1):
        s = ft[i] + stale
        nxt = ft[i + 1] if i + 1 < len(ft) else math.inf
        if ws <= s < we and s < nxt:
            ev.append((s, 2, i))
    ev.sort()
    return ev


QUEUE_CREDIT = {"strict": 0.0, "half": 0.5}


def replay(product: str, horizon_params: str | None, prints_mode: str,
           start_ms: int | None, end_ms: int | None, min_cover_s: float | None,
           queue: str = "half") -> dict:
    credit = QUEUE_CREDIT[queue]
    p0 = live_params(product, horizon_params)
    mk = load_markets(product, start_ms, end_ms)
    books = load_books(product, mk["slug"].to_list())
    prints, cover = load_prints(product, prints_mode)
    skipped: Counter = Counter()
    fills: list[dict] = []
    windows: list[dict] = []
    reasons: Counter = Counter()
    placements = cancels = stale = 0
    for row in mk.iter_rows(named=True):
        slug, ws, we = row["slug"], int(row["window_start"]), int(row["window_end"])
        ws_ms, we_ms = ws * 1000, we * 1000
        _, p = p0.arm(float(ws))
        cutoff = we_ms - int(round(p.stop_quoting_s * 1000))
        if slug not in books:
            skipped["no books"] += 1
            continue
        if cover is not None and not _covered(cover, ws_ms, we_ms):
            skipped["prints not covered (T&S)"] += 1
            continue
        ft, fo, fb = books[slug]
        i0, i1 = bisect_left(ft, ws_ms), bisect_left(ft, we_ms)
        first = ft[i0] if i0 < i1 else None
        last = ft[i1 - 1] if i0 < i1 else None
        if first is None or last < cutoff - COVER_TOL_MS:
            skipped["books do not reach the cutoff"] += 1
            continue
        partial = first > ws_ms + COVER_TOL_MS
        if min_cover_s is None and partial:
            skipped["books start late (use --min-cover-s)"] += 1
            continue
        if min_cover_s is not None and (cutoff - first) < min_cover_s * 1000:
            skipped["books cover less than --min-cover-s"] += 1
            continue
        pts, ppx, pqty = prints.get(slug, ([], [], []))
        a, b = bisect_left(pts, ws_ms), bisect_right(pts, we_ms)
        tick = float(row["tick"])
        w = Window(slug, ws_ms, we_ms, tick, p, ft, fo, fb, i0, i1,
                   pts[a:b], ppx[a:b], pqty[a:b], credit)
        # the last frame before the window opens is the book the rule starts from
        for t_ms, _kind, fi in window_events(ft, ws_ms, we_ms, cutoff, p, i0, i1):
            w.decide(t_ms, fi)
        w.finish()
        reasons.update(w.reasons)
        placements += w.placements
        cancels += w.cancels
        stale += w.stale
        # markouts on the venue mid, from the window's own two-sided open frames
        mt = np.array([ft[i] for i in range(i0, i1)
                       if fo[i] and fb[i].mid is not None], dtype=np.int64)
        mm = np.array([fb[i].mid for i in range(i0, i1)
                       if fo[i] and fb[i].mid is not None], dtype=float)
        y = 1.0 if row["up_won"] else 0.0
        pnl = 0.0
        for o in w.fills:
            sgn = 1 if o.side == "bid" else -1
            settle = sgn * (y - o.price) * 100
            pnl += settle
            rec = dict(slug=slug, side=sgn, price=o.price, t_ms=o.filled_ms,
                       placed_ms=o.placed_ms, live_ms=o.live_ms, dead_ms=o.dead_ms,
                       queue=o.queue, qcur=o.qcur, through=o.through, settle_c=settle,
                       trigger=o.trigger,
                       mo5_c=sgn * (_asof(mt, mm, o.filled_ms + 5000) - o.price) * 100,
                       mo30_c=sgn * (_asof(mt, mm, o.filled_ms + 30000) - o.price) * 100,
                       touch=o.touch[-TOUCH_KEEP:])
            fills.append(rec)
        windows.append(dict(slug=slug, ws=ws, fills=len(w.fills), pnl_c=pnl,
                            max_abs_q=w.max_abs_q, partial=partial,
                            placements=w.placements, cancels=w.cancels))
    return dict(product=product, horizon_params=p0.horizon, prints=prints_mode, queue=queue,
                skipped=dict(skipped), fills=fills, windows=windows, reasons=dict(reasons),
                placements=placements, cancels=cancels, stale=stale)


def cluster_ci(x: np.ndarray, g: np.ndarray) -> tuple[float, float, float, int]:
    """Mean with a window-clustered t interval (G - 1 df), as r7_maker_postures.py."""
    n = len(x)
    if n == 0:
        return float("nan"), float("nan"), float("nan"), 0
    m = x.mean()
    ug = np.unique(g)
    G = len(ug)
    if G < 2:
        return float(m), float("nan"), float("nan"), G
    s = np.array([(x[g == k] - m).sum() for k in ug])
    se = np.sqrt((s**2).sum() * G / (G - 1)) / n
    q = stats.t.ppf(0.975, G - 1)
    return float(m), float(m - q * se), float(m + q * se), G


def summarize(res: dict, min_cover_s: float | None) -> dict:
    fl = res["fills"]
    wins = res["windows"]
    n = len(wins)
    g = np.array([f["slug"] for f in fl]) if fl else np.array([])
    out = dict(product=res["product"], horizon_params=res["horizon_params"],
               prints=res["prints"], queue=res["queue"], windows=n,
               windows_partial=sum(1 for w in wins if w["partial"]),
               skipped=res["skipped"], placements=res["placements"], cancels=res["cancels"],
               fills=len(fl), fills_per_window=round(len(fl) / n, 3) if n else float("nan"),
               stale_decisions=res["stale"], reasons=res["reasons"])
    if fl:
        for key, name in (("settle_c", "settle_c"), ("mo5_c", "mo5_c"), ("mo30_c", "mo30_c")):
            x = np.array([f[key] for f in fl], dtype=float)
            m, lo, hi, G = cluster_ci(x, g)
            out[name] = [round(m, 2), round(lo, 2), round(hi, 2)]
            out.setdefault("clusters", G)
        total = float(sum(f["settle_c"] for f in fl))
        by_w = [w["pnl_c"] for w in wins]
        best, worst = max(by_w), min(by_w)
        out["total_pnl_c"] = round(total, 2)
        out["best_window_pnl_c"] = round(best, 2)
        out["worst_window_pnl_c"] = round(worst, 2)
        out["best_window_share"] = round(best / total, 3) if total else float("nan")
        out["worst_window_share"] = round(worst / total, 3) if total else float("nan")
        out["windows_with_fills"] = sum(1 for w in wins if w["fills"])
    out["max_abs_q"] = max((w["max_abs_q"] for w in wins), default=0.0)
    out["min_cover_s"] = min_cover_s
    return out


def _print(s: dict) -> None:
    print(f"== {s['product']}  horizon params {s['horizon_params']}  prints {s['prints']}  "
          f"queue {s['queue']}")
    print(f"   windows {s['windows']} (partial {s['windows_partial']})  skipped {s['skipped']}")
    print(f"   placements {s['placements']}  cancels {s['cancels']}  fills {s['fills']}  "
          f"fills/window {s['fills_per_window']}  max |q| {s['max_abs_q']:g}")
    if s["fills"]:
        print(f"   settle c/contract {s['settle_c']} (window-clustered, G={s['clusters']})")
        print(f"   markout 5 s c {s['mo5_c']}   30 s c {s['mo30_c']}")
        print(f"   total pnl c {s['total_pnl_c']}  best window {s['best_window_pnl_c']} "
              f"(share {s['best_window_share']})  worst window {s['worst_window_pnl_c']} "
              f"(share {s['worst_window_share']})")
    print(f"   stale decisions {s['stale_decisions']}  reasons {s['reasons']}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--product", required=True, help="e.g. xrp-5m, eth-5m, xrp-1h")
    ap.add_argument("--horizon-params", default=None,
                    help="apply [live_<h>] on top (default: the product's own horizon)")
    ap.add_argument("--start", default=None, help="ISO, window start at or after")
    ap.add_argument("--end", default=None, help="ISO, window end at or before")
    ap.add_argument("--prints", default="tns", choices=["tns", "stream"])
    ap.add_argument("--queue", default="half", choices=list(QUEUE_CREDIT),
                    help="queue ahead: strict (only prints consume it) or half (also half of "
                         "each unexplained drop in displayed size at our price; calibrated "
                         "on our Dec 7 live fills, reports/fill_model_calibration_20261207.json)")
    ap.add_argument("--min-cover-s", type=float, default=None,
                    help="also replay windows whose books start late, if they cover this many s")
    ap.add_argument("--trace", type=int, default=0,
                    help="print the first N fills with their queue and touch prints")
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    start_ms = _ms(a.start) if a.start else None
    end_ms = _ms(a.end) if a.end else None
    res = replay(a.product, a.horizon_params, a.prints, start_ms, end_ms,
                 a.min_cover_s, a.queue)
    s = summarize(res, a.min_cover_s)
    s["range"] = [a.start, a.end]
    _print(s)
    if a.trace:
        for f in res["fills"][: a.trace]:
            print(f"   fill {f['slug']} side {f['side']:+d} price {f['price']!r} "
                  f"placed {f['placed_ms']} live {f['live_ms']} queue {f['queue']!r} "
                  f"qcur {f['qcur']!r} through {f['through']} filled {f['t_ms']} "
                  f"settle {f['settle_c']:+.1f}c")
            print(f"       trigger {f['trigger']!r}")
            for tp, px, z in f["touch"]:
                print(f"       touch print t={tp} px={px!r} qty={z!r}")
    if a.json:
        Path(a.json).write_text(json.dumps(s, indent=1, default=str))


if __name__ == "__main__":
    main()
