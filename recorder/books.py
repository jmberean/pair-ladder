"""Live order-book recorder for international Up/Down markets (read-only research).

The Up and Down books are one mirrored book (review 0c.1): every Up bid at p is a Down
ask at 1 - p with the same size. We store the Up book only (one contract, Up terms)
and check the mirror on every snapshot instead of summing both, which would double
count liquidity.

The two books in one POST /books call can be snapshotted a few ms apart on an active
market; mirror mismatches then come from that skew (server_skew_ms != 0), not from
extra liquidity. Analyses that need an exact book should filter server_skew_ms == 0.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from decimal import Decimal

import polars as pl

from config.loader import Product
from recorder.store import Store
from venues.pm_intl_ro.client import IntlReadOnlyClient
from venues.pm_intl_ro.parse import MarketRecord, parse_market

log = logging.getLogger(__name__)

Level = tuple[Decimal, Decimal]


@dataclass(frozen=True)
class Book:
    asset_id: str
    ts_ms: int
    hash: str
    bids: list[Level]  # best first (descending price)
    asks: list[Level]  # best first (ascending price)
    tick: str | None
    last_trade: str | None


def parse_book(b: dict) -> Book:
    def lv(xs: list[dict]) -> list[Level]:
        return [(Decimal(x["price"]), Decimal(x["size"])) for x in xs]

    return Book(
        asset_id=str(b["asset_id"]),
        ts_ms=int(b["timestamp"]),
        hash=b.get("hash", ""),
        bids=sorted(lv(b.get("bids") or []), key=lambda x: -x[0]),
        asks=sorted(lv(b.get("asks") or []), key=lambda x: x[0]),
        tick=b.get("tick_size"),
        last_trade=b.get("last_trade_price"),
    )


def mirror_mismatches(up: Book, down: Book, levels: int) -> int:
    """Levels in the top `levels` of each Up side with no Down mirror at 1 - p."""
    d_asks = {1 - p: s for p, s in down.asks}
    d_bids = {1 - p: s for p, s in down.bids}
    bad = sum(d_asks.get(p) != s for p, s in up.bids[:levels])
    bad += sum(d_bids.get(p) != s for p, s in up.asks[:levels])
    return bad


def snapshot_row(m: MarketRecord, up: Book, down: Book, recv_ms: int, levels: int) -> dict:
    def px(xs):
        return [float(p) for p, _ in xs[:levels]]

    def sz(xs):
        return [float(s) for _, s in xs[:levels]]

    return {
        "recv_ms": recv_ms,
        "server_ms": up.ts_ms,
        "server_skew_ms": up.ts_ms - down.ts_ms,
        "window_start": m.window_start,
        "sec": (up.ts_ms / 1000.0) - m.window_start,
        "up_hash": up.hash,
        "down_hash": down.hash,
        "best_bid": float(up.bids[0][0]) if up.bids else None,
        "best_ask": float(up.asks[0][0]) if up.asks else None,
        "bid_size": float(up.bids[0][1]) if up.bids else None,
        "ask_size": float(up.asks[0][1]) if up.asks else None,
        "bid_px": px(up.bids), "bid_sz": sz(up.bids),
        "ask_px": px(up.asks), "ask_sz": sz(up.asks),
        "n_bid_levels": len(up.bids), "n_ask_levels": len(up.asks),
        "tick": up.tick,
        "last_trade": up.last_trade,
        "mirror_mismatch": mirror_mismatches(up, down, levels),
    }


@dataclass
class RecorderStats:
    ticks: int = 0
    snapshots: int = 0
    errors: int = 0
    late_ticks: int = 0
    mirror_bad_snapshots: int = 0
    files: int = 0


class BookRecorder:
    def __init__(self, client: IntlReadOnlyClient, store: Store, product: Product,
                 cfg: dict) -> None:
        self.c, self.store, self.p = client, store, product
        self.interval = float(cfg["interval_s"])
        self.lead = int(cfg["lead_s"])
        self.levels = int(cfg["levels"])
        self.flush_s = float(cfg["flush_s"])
        self.refresh_s = float(cfg["market_refresh_s"])
        self.markets: dict[int, MarketRecord] = {}
        self.buf: list[dict] = []
        self.stats = RecorderStats()
        self._last_refresh = 0.0
        self._last_flush = time.monotonic()

    async def refresh_markets(self) -> None:
        now = int(time.time())
        wanted = self.p.window_starts(now - self.p.tenor_s + 1, now + self.lead + 1)
        for ws in list(self.markets):
            if ws not in wanted:
                del self.markets[ws]
        for ws in wanted:
            if ws in self.markets:
                continue
            ev = await self.c.get_event_by_slug(self.p.slug(ws))
            if ev is None:
                continue  # not created yet
            self.markets[ws] = parse_market(ev, product=self.p.name, window_start=ws,
                                            tenor_s=self.p.tenor_s, fetched_at=now)
        self._last_refresh = time.monotonic()

    async def tick(self) -> None:
        if time.monotonic() - self._last_refresh >= self.refresh_s:
            await self.refresh_markets()
        if not self.markets:
            return
        ids = [t for m in self.markets.values() for t in (m.up_token_id, m.down_token_id)]
        raw = await self.c.get_books(ids)
        recv_ms = int(time.time() * 1000)
        books = {b.asset_id: b for b in map(parse_book, raw)}
        for m in self.markets.values():
            up, down = books.get(m.up_token_id), books.get(m.down_token_id)
            if up is None or down is None:
                continue
            row = snapshot_row(m, up, down, recv_ms, self.levels)
            self.stats.mirror_bad_snapshots += row["mirror_mismatch"] > 0
            self.buf.append(row)
            self.stats.snapshots += 1

    def flush(self) -> None:
        if not self.buf:
            return
        df = pl.DataFrame(self.buf)
        first = int(df["recv_ms"].min())
        self.store.write("books", first // 1000, df.with_columns(
            pl.col("window_start").cast(pl.Int64)), name=f"{first}")
        self.buf = []
        self.stats.files += 1
        self._last_flush = time.monotonic()

    async def run(self, duration_s: float | None = None) -> RecorderStats:
        start = time.monotonic()
        next_t = start
        try:
            while duration_s is None or time.monotonic() - start < duration_s:
                try:
                    await self.tick()
                except Exception as e:
                    self.stats.errors += 1
                    log.warning("tick failed: %s", e)
                self.stats.ticks += 1
                if time.monotonic() - self._last_flush >= self.flush_s:
                    self.flush()
                next_t += self.interval
                delay = next_t - time.monotonic()
                if delay < 0:
                    # Never burst to catch up: skip missed ticks and count them.
                    self.stats.late_ticks += 1
                    next_t = time.monotonic()
                else:
                    await asyncio.sleep(delay)
        finally:
            self.flush()
        return self.stats
