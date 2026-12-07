"""Polymarket US recorder: every trade print and the live books of Up/Down windows.

Read-only research (plan 7.9, Phase 1): no orders. It is what E2 needs on the venue we
would trade, since only the keyed markets WebSocket gives each print's taker side.

Output (data root from [record] in config/live_us.toml):
  us/raw_ws/date=YYYY-MM-DD/HH.jsonl.gz   every frame and connection event, as received
  us/<product>/trades/date=.../<first_recv_ms>.parquet   parsed prints
  us/<product>/books/date=.../<first_recv_ms>.parquet    parsed book frames, top levels
  us/<product>/markets/date=.../<window_start>.parquet   settled market record, one per window

The raw log is the source of truth. Field names, units and the price convention of
short-intent prints are not settled by the docs (VERIFY); parsing accepts camelCase and
snake_case, and anything it cannot place stays in the raw log only.

Windows come from documented market fields (venues/pm_us/markets.py), never from slugs.
The open-markets listing shows only the current window: the next ones already exist with
status MARKET_STATUS_CLOSED until they open (seen 2026-12-06). To be subscribed before a
window opens, the recorder looks up the next windows by a slug built from
the slug prefix of the product's listed window (or [record] slug_template before one is
seen; ETH, SOL and XRP use prefixes such as "cpceth-eth-updown-5m-") and accepts one only
if its own assetPriceTerms match (asset, horizon, windowStart). The slug is a lookup
key, not a source of timing; a miss is counted and the window is still picked up from
the listing once it opens.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import re
import time
from collections import defaultdict
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import polars as pl

from recorder.clock import ntp_offset
from recorder.store import Store
from venues.pm_us.auth import Signer
from venues.pm_us.client import ApiError, UsClient
from venues.pm_us.markets import UP_DOWN, Window, parse_window, updown_windows
from venues.pm_us.ws import MARKET_DATA, TRADE, MarketStream

log = logging.getLogger(__name__)

TRADE_SCHEMA = {
    "recv_ms": pl.Int64,
    "trade_ms": pl.Int64,
    "trade_ns": pl.Int64,
    "slug": pl.String,
    "window_start": pl.Int64,
    "sec": pl.Float64,
    "price": pl.Float64,
    "qty": pl.Float64,
    "qty_unit": pl.String,
    "taker_buys_up": pl.Boolean,
    "maker_side": pl.String,
    "maker_intent": pl.String,
    "maker_outcome_side": pl.String,
    "maker_action": pl.String,
    "taker_side": pl.String,
    "taker_intent": pl.String,
    "taker_outcome_side": pl.String,
    "taker_action": pl.String,
    "trade_id": pl.String,
    "state": pl.String,
    "request_id": pl.String,
}

BOOK_SCHEMA = {
    "recv_ms": pl.Int64,
    "server_ms": pl.Int64,
    "slug": pl.String,
    "window_start": pl.Int64,
    "sec": pl.Float64,
    "state": pl.String,
    "best_bid": pl.Float64,
    "best_ask": pl.Float64,
    "bid_size": pl.Float64,
    "ask_size": pl.Float64,
    "bid_px": pl.List(pl.Float64),
    "bid_sz": pl.List(pl.Float64),
    "ask_px": pl.List(pl.Float64),
    "ask_sz": pl.List(pl.Float64),
    "n_bid_levels": pl.Int32,
    "n_ask_levels": pl.Int32,
    "shares_traded": pl.Float64,
    "last_trade": pl.Float64,
    "request_id": pl.String,
}


# ---- parsing (pure) ----------------------------------------------------------------------


def pick(d: dict, *keys: str) -> Any:
    for k in keys:
        if k in d:
            return d[k]
    return None


def num(v: Any) -> float | None:
    """A number, a numeric string, or a money object {"value": "0.55", "currency": ...}."""
    if isinstance(v, dict):
        v = v.get("value")
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def iso_ns(v: Any) -> int | None:
    """Exact epoch ns from an ISO time (any fraction length, 'Z' or offset) or from epoch
    s, ms or ns. Integer arithmetic only, so times match the Time & Sales file exactly."""
    if v is None or v == "":
        return None
    if isinstance(v, int) or (isinstance(v, str) and v.isdigit()):
        x = int(v)
        return x if x > 10**17 else x * 10**6 if x > 10**11 else x * 10**9
    if isinstance(v, float):
        return int(v) if v > 1e17 else round(v * 1e6) if v > 1e11 else round(v * 1e9)
    s = str(v).strip().replace("Z", "+00:00")
    frac = 0
    if "." in s:
        head, rest = s.split(".", 1)
        digits = ""
        for ch in rest:
            if not ch.isdigit():
                break
            digits += ch
        frac = int(digits[:9].ljust(9, "0")) if digits else 0
        s = head + rest[len(digits):]
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp()) * 10**9 + frac


def iso_ms(v: Any) -> int | None:
    ns = iso_ns(v)
    return None if ns is None else ns // 10**6


def frame_kind(msg: dict) -> str:
    if "trade" in msg:
        return "trade"
    if "marketData" in msg or "market_data" in msg:
        return "book"
    if "marketDataLite" in msg or "market_data_lite" in msg:
        return "lite"
    if "error" in msg:
        return "error"
    return "other"


def parse_trade(msg: dict, recv_ms: int) -> dict | None:
    """One print, in Up terms. Seen on the wire (2026-12-06, 407 prints):

    - price is the Up (Yes) price for every intent, short ones included, and `side` is
      the Up-book side: a taker BUY_SHORT is ORDER_SIDE_SELL at the Up price. Maker and
      taker sides are always opposite, so taker_buys_up = taker side is BUY.
    - quantity is in contracts although it is labelled USD: sums of quantity and of
      quantity * price track the market's sharesTraded and notionalTraded alike.
    - intent is ORDER_INTENT_UNDEFINED for one party on some prints; side never is.
    """
    t = msg.get("trade")
    if not isinstance(t, dict):
        return None
    slug = pick(t, "marketSlug", "market_slug")
    if not slug:
        return None
    qty = pick(t, "quantity", "qty")
    maker = t.get("maker") or {}
    taker = t.get("taker") or {}
    return {
        "recv_ms": recv_ms,
        "trade_ms": iso_ms(tt := pick(t, "tradeTime", "trade_time", "transactTime",
                                      "transact_time")),
        "trade_ns": iso_ns(tt),
        "slug": slug,
        "price": num(pick(t, "price", "px")),
        "qty": num(qty),
        "qty_unit": qty.get("currency") if isinstance(qty, dict) else None,
        "taker_buys_up": {"ORDER_SIDE_BUY": True, "ORDER_SIDE_SELL": False}.get(
            taker.get("side")),
        "maker_side": maker.get("side"),
        "maker_intent": maker.get("intent"),
        "maker_outcome_side": maker.get("outcomeSide"),
        "maker_action": maker.get("action"),
        "taker_side": taker.get("side"),
        "taker_intent": taker.get("intent"),
        "taker_outcome_side": taker.get("outcomeSide"),
        "taker_action": taker.get("action"),
        "trade_id": t.get("id"),
        "state": t.get("state"),
        "request_id": pick(msg, "requestId", "request_id"),
    }


def _levels(xs: Any, n: int) -> tuple[list[float], list[float]]:
    px, sz = [], []
    for lv in (xs or [])[:n]:
        p, q = num(pick(lv, "px", "price")), num(pick(lv, "qty", "quantity", "size"))
        if p is not None and q is not None:
            px.append(p)
            sz.append(q)
    return px, sz


def parse_book(msg: dict, recv_ms: int, levels: int) -> dict | None:
    """Levels arrive sorted best first (markets page). Whether a frame is a full book or
    a change is not documented (VERIFY); each frame is stored as received."""
    b = pick(msg, "marketData", "market_data")
    if not isinstance(b, dict):
        return None
    slug = pick(b, "marketSlug", "market_slug")
    if not slug:
        return None
    bids, asks = b.get("bids") or [], pick(b, "offers", "asks") or []
    bp, bs = _levels(bids, levels)
    ap, as_ = _levels(asks, levels)
    stats = b.get("stats") or {}
    return {
        "recv_ms": recv_ms,
        "server_ms": iso_ms(pick(b, "transactTime", "transact_time")),
        "slug": slug,
        "state": b.get("state"),
        "best_bid": bp[0] if bp else None,
        "best_ask": ap[0] if ap else None,
        "bid_size": bs[0] if bs else None,
        "ask_size": as_[0] if as_ else None,
        "bid_px": bp, "bid_sz": bs, "ask_px": ap, "ask_sz": as_,
        "n_bid_levels": len(bids), "n_ask_levels": len(asks),
        "shares_traded": num(pick(stats, "sharesTraded", "shares_traded")),
        "last_trade": num(pick(stats, "lastTradePx", "last_trade_px")),
        "request_id": pick(msg, "requestId", "request_id"),
    }


_SLUG_TIME = re.compile(r"^(?P<prefix>.+-)\d{4}-\d{2}-\d{2}-\d{4}z$")


def slug_prefix(slug: str) -> str | None:
    """The part of a window slug before its time stamp, e.g. "cpceth-eth-updown-5m-".
    A lookup key for windows that are not listed yet; never a source of timing."""
    m = _SLUG_TIME.match(slug)
    return m.group("prefix") if m else None


def tenor_s(horizon: str) -> int:
    """Seconds in a horizon such as "5m", "15m", "1h" or "1d"."""
    unit = {"m": 60, "h": 3600, "d": 86400}[horizon[-1]]
    return int(horizon[:-1]) * unit


def product_of(m: dict) -> str | None:
    a = m.get("assetPriceTerms") or {}
    sym, hz = (a.get("asset") or {}).get("symbol"), a.get("horizon")
    return f"{sym}-{hz}" if sym and hz else None


def settlement_row(m: dict, fetched_ms: int) -> dict | None:
    """The settled record of an Up/Down window, or None while it is unresolved.

    Up is Yes: the description reads "will settle to Up if ...", outcomes are
    ["Yes", "No"] and the Yes side is the long one. Anything else raises.
    """
    a = m.get("assetPriceTerms") or {}
    if a.get("marketType") != UP_DOWN or m.get("status") != "MARKET_STATUS_RESOLVED":
        return None
    outcomes, prices = m.get("outcomes"), m.get("outcomePrices")
    outcomes = json.loads(outcomes) if isinstance(outcomes, str) else outcomes
    prices = json.loads(prices) if isinstance(prices, str) else prices
    if outcomes != ["Yes", "No"] or not prices or len(prices) != 2:
        raise ValueError(f"{m.get('slug')}: unexpected outcomes {outcomes} / {prices}")
    yes, no = float(prices[0]), float(prices[1])
    if {yes, no} != {0.0, 1.0}:
        raise ValueError(f"{m.get('slug')}: settlement prices {prices} are not 0/1")
    start, end = iso_ms(a.get("windowStart")), iso_ms(a.get("windowEnd"))
    if start is None or end is None:
        raise ValueError(f"{m.get('slug')}: no window bounds")
    return {
        "window_start": start // 1000,
        "window_end": end // 1000,
        "slug": m["slug"],
        "product": product_of(m),
        "up_won": yes == 1.0,
        "price_to_beat": num(a.get("priceToBeat")),
        "index_symbol": a.get("indexSymbol"),
        "fee_coefficient": num(m.get("feeCoefficient")),
        "tick": num(m.get("orderPriceMinTickSize")),
        "min_qty": num(m.get("minimumTradeQty")),
        "status": m.get("status"),
        "fetched_ms": fetched_ms,
        "raw": json.dumps(m, sort_keys=True),
    }


# ---- recorder ----------------------------------------------------------------------------


@dataclass(frozen=True)
class RecordParams:
    data_root: str
    assets: tuple[str, ...]
    horizons: tuple[str, ...]
    book_lead_s: float
    lookahead_s: float
    slug_template: str
    levels: int
    refresh_s: float
    raw_flush_s: float
    flush_s: float
    settle_delay_s: float
    settle_retry_s: float
    settle_per_refresh: int
    retire_grace_s: float
    stall_s: float
    max_backoff_s: float
    rescan_days: int
    clock_check_s: float = 600.0
    clock_server: str = "time.apple.com"

    @classmethod
    def from_config(cls, cfg: dict) -> RecordParams:
        r = dict(cfg["record"])
        r["horizons"] = tuple(r["horizons"])
        r["assets"] = tuple(r.get("assets") or [r["asset"]])
        return cls(**{k: r[k] for k in cls.__dataclass_fields__ if k in r})

    def products(self) -> list[tuple[str, str]]:
        return [(a, h) for a in self.assets for h in self.horizons]


@dataclass
class RecordStats:
    trades: int = 0
    books: int = 0
    lite: int = 0
    server_errors: int = 0
    other_frames: int = 0
    unplaced: int = 0          # prints or books for a slug we have no window for
    lookahead_found: int = 0
    lookahead_misses: int = 0
    refreshes: int = 0
    refresh_errors: int = 0
    subscribed_trade: int = 0
    subscribed_book: int = 0
    settled: int = 0
    settle_errors: int = 0
    files: int = 0
    gaps: int = 0              # times the process stopped running (sleep, suspend)
    gap_s: float = 0.0
    clock_checks: int = 0
    clock_offset_ms_max_abs: float | None = None
    first_server_error: str | None = None


@dataclass
class _Sub:
    kind: str
    slugs: tuple[str, ...]


class UsRecorder:
    def __init__(self, client: UsClient, signer: Signer | None, params: RecordParams,
                 ws_base: str) -> None:
        self.c, self.p = client, params
        self.root = Path(params.data_root)
        self.stores: dict[str, Store] = {}
        self.windows: dict[str, Window] = {}
        self.subs: dict[str, _Sub] = {}
        self.trade_slugs: set[str] = set()
        self.book_slugs: set[str] = set()
        self.settle_due: dict[str, float] = {}   # slug -> next attempt (epoch s)
        self.settled: set[str] = set()
        self.not_found: dict[str, float] = {}    # slug -> retry after (epoch s)
        self.prefixes: dict[tuple[str, str], str] = {}  # learned from listed windows
        self.raw: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.trades: dict[str, list[dict]] = defaultdict(list)
        self.books: dict[str, list[dict]] = defaultdict(list)
        self.stats = RecordStats()
        self.stream = (MarketStream(ws_base, signer, self.on_frame, self.on_event,
                                    stall_s=params.stall_s,
                                    max_backoff_s=params.max_backoff_s,
                                    # research record stays single-socket (E4 comparability)
                                    connections=1)
                       if signer is not None else None)

    # ---- incoming ----------------------------------------------------------------------

    def _raw(self, recv_ms: int, rec: dict) -> None:
        dt = datetime.fromtimestamp(recv_ms / 1000, UTC)
        line = json.dumps({"recv_ms": recv_ms, **rec}, separators=(",", ":"))
        self.raw[(dt.strftime("%Y-%m-%d"), dt.strftime("%H"))].append(line)

    def on_event(self, recv_ms: int, ev: dict) -> None:
        self._raw(recv_ms, {"event": ev})

    def _place(self, row: dict) -> str | None:
        w = self.windows.get(row["slug"])
        prod = product_of(w.raw) if w else None
        if w is None or prod is None:
            self.stats.unplaced += 1
            return None
        row["window_start"] = int(w.start)
        t = row.get("trade_ms") or row.get("server_ms") or row["recv_ms"]
        row["sec"] = t / 1000 - w.start
        return prod

    def on_frame(self, recv_ms: int, msg: dict) -> None:
        self._raw(recv_ms, {"msg": msg})
        kind = frame_kind(msg)
        if kind == "trade":
            row = parse_trade(msg, recv_ms)
            if row and (prod := self._place(row)):
                self.trades[prod].append(row)
                self.stats.trades += 1
        elif kind == "book":
            row = parse_book(msg, recv_ms, self.p.levels)
            if row and (prod := self._place(row)):
                self.books[prod].append(row)
                self.stats.books += 1
        elif kind == "lite":
            self.stats.lite += 1
        elif kind == "error":
            self.stats.server_errors += 1
            if self.stats.first_server_error is None:
                self.stats.first_server_error = json.dumps(msg)[:500]
            log.warning("server error frame: %s", json.dumps(msg)[:300])
        else:
            self.stats.other_frames += 1

    # ---- windows and subscriptions ------------------------------------------------------

    async def _subscribe(self, kind: str, slugs: list[str]) -> None:
        if not slugs:
            return
        if self.stream is None:  # check mode: nothing is sent
            return
        for rid in await self.stream.add(kind, slugs):
            self.subs[rid] = _Sub(kind, self.stream.subs[rid][1])

    async def lookahead(self, now: float) -> None:
        """Find windows that start within lookahead_s, before they open."""
        for asset, h in self.p.products():
            ten = tenor_s(h)
            first = (int(now) // ten + 1) * ten
            for t in range(first, int(now + self.p.lookahead_s) + 1, ten):
                dt = datetime.fromtimestamp(t, UTC)
                pre = self.prefixes.get((asset, h))
                slug = (f"{pre}{dt:%Y-%m-%d-%H%M}z" if pre else
                        self.p.slug_template.format(asset=asset, horizon=h, t=dt))
                if slug in self.windows or self.not_found.get(slug, 0) > now:
                    continue
                try:
                    m = await self.c.market(slug)
                except ApiError as e:
                    if e.status != 404:
                        raise
                    m = {}
                w = parse_window(m) if m.get("slug") == slug else None
                if (w is None or product_of(m) != f"{asset}-{h}"
                        or int(w.start) != t):
                    self.stats.lookahead_misses += 1
                    self.not_found[slug] = now + self.p.refresh_s * 4
                    log.info("lookahead miss: %s", slug)
                    continue
                self.windows[slug] = w
                self.stats.lookahead_found += 1

    async def refresh(self, now: float | None = None) -> None:
        now = time.time() if now is None else now
        ms = await self.c.markets(categories="crypto", active=True, closed=False)
        for asset, h in self.p.products():
            for w in updown_windows(ms, asset, h):
                self.windows.setdefault(w.slug, w)
                if pre := slug_prefix(w.slug):
                    self.prefixes[(asset, h)] = pre
        try:
            await self.lookahead(now)
        except Exception as e:  # the listing still finds the window when it opens
            self.stats.refresh_errors += 1
            log.warning("lookahead failed: %r", e)
        live = sorted((w for w in self.windows.values() if w.end > now),
                      key=lambda w: w.start)
        new_t = [w.slug for w in live if w.slug not in self.trade_slugs]
        new_b = [w.slug for w in live
                 if w.slug not in self.book_slugs and w.start - self.p.book_lead_s <= now]
        await self._subscribe(TRADE, new_t)
        await self._subscribe(MARKET_DATA, new_b)
        self.trade_slugs.update(new_t)
        self.book_slugs.update(new_b)
        self.stats.subscribed_trade += len(new_t)
        self.stats.subscribed_book += len(new_b)
        for rid, sub in list(self.subs.items()):
            ends = [self.windows[s].end for s in sub.slugs if s in self.windows]
            if ends and max(ends) + self.p.retire_grace_s < now:
                if self.stream:
                    await self.stream.remove(rid)
                del self.subs[rid]
        for w in list(self.windows.values()):
            if w.end + self.p.settle_delay_s < now and w.slug not in self.settled:
                self.settle_due.setdefault(w.slug, w.end + self.p.settle_delay_s)
        await self.settle_some(now)
        for slug in [s for s in self.windows if s in self.settled]:
            if not any(slug in sub.slugs for sub in self.subs.values()):
                del self.windows[slug]
        for slug in [s for s, t in self.not_found.items() if t < now - 3600]:
            del self.not_found[slug]
        self.stats.refreshes += 1

    def store(self, product: str) -> Store:
        if product not in self.stores:
            self.stores[product] = Store(self.root, product, venue="us")
        return self.stores[product]

    async def settle_some(self, now: float) -> None:
        due = sorted((t, s) for s, t in self.settle_due.items() if t <= now)
        for _, slug in due[:self.p.settle_per_refresh]:
            try:
                m = await self.c.market(slug)
                row = settlement_row(m, int(time.time() * 1000))
            except Exception as e:
                self.stats.settle_errors += 1
                log.warning("settle %s: %r", slug, e)
                self.settle_due[slug] = now + self.p.settle_retry_s
                continue
            if row is None:
                self.settle_due[slug] = now + self.p.settle_retry_s
                continue
            self.store(row["product"]).write("markets", row["window_start"],
                                             pl.DataFrame([row]))
            self.settled.add(slug)
            self.settle_due.pop(slug, None)
            self.stats.settled += 1

    def rescan_unsettled(self, now: float) -> int:
        """Slugs with recorded prints but no settled record (e.g. the recorder was down
        when they ended). Queued for settlement."""
        n = 0
        for asset, h in self.p.products():
            st = self.store(f"{asset}-{h}")
            files = st.files("trades", int(now) - 86400 * self.p.rescan_days, int(now))
            if not files:
                continue
            df = pl.concat([pl.read_parquet(f, columns=["slug", "window_start"])
                            for f in files]).unique()
            for slug, ws in df.iter_rows():
                if not st.path("markets", ws).exists() and slug not in self.settle_due:
                    self.settle_due[slug] = now
                    n += 1
        return n

    # ---- output --------------------------------------------------------------------------

    def flush_raw(self) -> None:
        for (day, hour), lines in self.raw.items():
            p = self.root / "us" / "raw_ws" / f"date={day}" / f"{hour}.jsonl.gz"
            p.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(p, "at") as f:  # one gzip member per flush; readers handle it
                f.write("\n".join(lines) + "\n")
        self.raw.clear()

    def flush_tables(self) -> None:
        for table, bufs, schema in (("trades", self.trades, TRADE_SCHEMA),
                                    ("books", self.books, BOOK_SCHEMA)):
            for prod, rows in bufs.items():
                if not rows:
                    continue
                first = min(r["recv_ms"] for r in rows)
                df = pl.DataFrame(rows, schema=schema)
                self.store(prod).write(table, first // 1000, df, name=str(first))
                self.stats.files += 1
            bufs.clear()

    def flush(self) -> None:
        self.flush_raw()
        self.flush_tables()

    # ---- main loops --------------------------------------------------------------------

    async def check(self) -> dict:
        """Public part only (no key): what would be subscribed right now."""
        now = time.time()
        await self.refresh(now)
        out: dict[str, Any] = {"now": datetime.fromtimestamp(now, UTC).isoformat()}
        for asset, h in self.p.products():
            ws = sorted((w for w in self.windows.values()
                         if product_of(w.raw) == f"{asset}-{h}" and w.end > now),
                        key=lambda w: w.start)
            out[f"{asset}-{h}"] = {
                "open_windows": len(ws),
                "first": ws[0].slug if ws else None,
                "last": ws[-1].slug if ws else None,
                "book_now": [w.slug for w in ws if w.start - self.p.book_lead_s <= now],
                "fee_coefficients": sorted({w.fee_coefficient for w in ws}, key=str),
                "ticks": sorted({w.tick for w in ws}),
            }
        out["would_subscribe"] = {"trade": len(self.trade_slugs), "book": len(self.book_slugs)}
        out["unsettled_with_prints"] = self.rescan_unsettled(now)
        return out

    GAP_S = 5.0
    _clock = staticmethod(time.time)  # wall clock: a monotonic clock stops during sleep

    async def _watch_gaps(self) -> None:
        """A task that only sleeps: a wall-clock jump means the process did not run
        (machine asleep, process suspended). Frames sent meanwhile are lost and the
        socket is probably dead, so the gap is logged and the stream reopened."""
        prev = self._clock()
        while True:
            await asyncio.sleep(0.25)
            now = self._clock()
            if now - prev > self.GAP_S:
                self.stats.gaps += 1
                self.stats.gap_s += now - prev
                self.on_event(int(now * 1000), {"event": "gap", "from_ms": int(prev * 1000),
                                                 "seconds": round(now - prev, 3)})
                log.warning("process did not run for %.1f s; reconnecting", now - prev)
                self._reconnect = True
            prev = now

    async def _watch_clock(self) -> None:
        """NTP offset every clock_check_s, logged as an event (Phase 1 clock gate)."""
        while True:
            r = await asyncio.to_thread(ntp_offset, self.p.clock_server)
            if r is not None:
                off, err = r
                self.stats.clock_checks += 1
                m = self.stats.clock_offset_ms_max_abs
                self.stats.clock_offset_ms_max_abs = max(abs(off), m or 0.0)
                self.on_event(int(time.time() * 1000), {
                    "event": "clock", "offset_ms": round(off, 3), "error_ms": round(err, 3),
                    "server": self.p.clock_server})
            await asyncio.sleep(self.p.clock_check_s)

    async def run(self, duration_s: float | None = None) -> dict:
        assert self.stream is not None, "run() needs a signer"
        t0 = self._clock()
        started = datetime.now(UTC).isoformat()
        queued = self.rescan_unsettled(time.time())
        stream_task = asyncio.create_task(self.stream.run())
        gap_task = asyncio.create_task(self._watch_gaps())
        clock_task = asyncio.create_task(self._watch_clock())
        self._reconnect = False
        last = {"refresh": -1e18, "raw": t0, "tables": t0}
        try:
            while duration_s is None or self._clock() - t0 < duration_s:
                m = self._clock()
                if self._reconnect:
                    self._reconnect = False
                    stream_task.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await stream_task
                    stream_task = asyncio.create_task(self.stream.run())
                if m - last["refresh"] >= self.p.refresh_s:
                    last["refresh"] = m
                    try:
                        await self.refresh()
                    except Exception as e:
                        self.stats.refresh_errors += 1
                        log.warning("refresh failed: %r", e)
                if m - last["raw"] >= self.p.raw_flush_s:
                    last["raw"] = m
                    self.flush_raw()
                if m - last["tables"] >= self.p.flush_s:
                    last["tables"] = m
                    self.flush_tables()
                if stream_task.done():
                    stream_task.result()  # surfaces an unexpected crash
                await asyncio.sleep(0.25)
        finally:
            for task in (stream_task, gap_task, clock_task):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self.flush()
            summary = {"started": started, "ended": datetime.now(UTC).isoformat(),
                       "seconds": round(self._clock() - t0, 1),
                       "queued_from_rescan": queued, **asdict(self.stats),
                       "stream": asdict(self.stream.stats)}
            p = self.root / "us" / "runs" / f"{started.replace(':', '')}.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(summary, indent=2))
            log.info("run summary written to %s", p)
        return summary
