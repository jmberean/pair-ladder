"""Poll BRTI constituent books, compute the proxy every tick, record to Parquet.

Per tick: proxy value and diagnostics plus each exchange's top of book and retrieval
lag (table brti_proxy). Every `snapshot_every` ticks: the trimmed books themselves
(table brti_books), so the calculation can be rerun if an interpretation changes.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass

import httpx
import numpy as np
import polars as pl

from index.brti import BrtiParams, BrtiProxy, ExchangeBook, clean_book
from index.exchanges import PARSERS
from recorder.store import Store

log = logging.getLogger(__name__)


def trim(book: ExchangeBook, within: float) -> ExchangeBook:
    b = book.bids[book.bids[:, 0] >= book.bids[0, 0] * (1 - within)]
    a = book.asks[book.asks[:, 0] <= book.asks[0, 0] * (1 + within)]
    return ExchangeBook(book.exchange, book.retrieval_time, b, a)


@dataclass
class ProxyStats:
    ticks: int = 0
    published: int = 0
    failures: int = 0
    fetch_errors: int = 0
    late_ticks: int = 0


class BrtiRecorder:
    def __init__(self, cfg: dict, store: Store, snapshot_every: int = 60,
                 flush_every: int = 60) -> None:
        b = cfg["brti"]
        self.params = BrtiParams.from_config(cfg)
        self.proxy = BrtiProxy(self.params)
        self.sources = {k: (v[0], PARSERS[v[1]]) for k, v in b["exchanges"].items()}
        self.keep_within = float(b["keep_within"])
        self.interval = float(b["poll_interval_s"])
        self.timeout = float(cfg["http"]["timeout_s"])
        self.ua = cfg["http"]["user_agent"]
        self.store = store
        self.snapshot_every = snapshot_every
        self.flush_every = flush_every
        self.books: dict[str, ExchangeBook | None] = {k: None for k in self.sources}
        self.rows: list[dict] = []
        self.snaps: list[dict] = []
        self.stats = ProxyStats()

    async def fetch(self, http: httpx.AsyncClient, name: str) -> None:
        url, parse = self.sources[name]
        try:
            t_req = time.time()  # Retrieval Time for a request/response API (section 3)
            r = await http.get(url)
            r.raise_for_status()
            bids, asks = parse(r.json())
            book = clean_book(name, t_req, bids, asks)
            # An erroneous book (None) replaces the previous one: it is disregarded now,
            # not silently replaced by older data.
            self.books[name] = trim(book, self.keep_within) if book is not None else None
        except Exception as e:  # keep the last good book; the lag rule ages it out
            self.stats.fetch_errors += 1
            log.debug("%s fetch failed: %s", name, e)

    def record(self, calc_time: float) -> None:
        res = self.proxy.compute(self.books, calc_time)
        row = {
            "calc_ms": int(calc_time * 1000),
            "value": res.value,
            "raw": res.raw,
            "n_used": len(res.used),
            "used": ",".join(res.used),
            "excluded": json.dumps(res.excluded, sort_keys=True),
            "cap": res.cap,
            "spacing": res.spacing,
            "utilized_depth": res.utilized_depth,
            "n_points": res.n_points,
        }
        for name, b in self.books.items():
            row[f"{name}_mid"] = b.mid if b is not None else None
            row[f"{name}_lag_ms"] = (int((calc_time - b.retrieval_time) * 1000)
                                     if b is not None else None)
        self.rows.append(row)
        self.stats.published += res.value is not None
        self.stats.failures += res.value is None
        if self.stats.ticks % self.snapshot_every == 0:
            for name, b in self.books.items():
                if b is not None:
                    self.snaps.append({
                        "calc_ms": row["calc_ms"], "exchange": name,
                        "retrieval_ms": int(b.retrieval_time * 1000),
                        "bid_px": b.bids[:, 0].tolist(), "bid_sz": b.bids[:, 1].tolist(),
                        "ask_px": b.asks[:, 0].tolist(), "ask_sz": b.asks[:, 1].tolist(),
                    })

    def flush(self) -> None:
        if self.rows:
            first = self.rows[0]["calc_ms"]
            self.store.write("brti_proxy", first // 1000, pl.DataFrame(self.rows,
                             infer_schema_length=None), name=str(first))
            self.rows = []
        if self.snaps:
            first = self.snaps[0]["calc_ms"]
            self.store.write("brti_books", first // 1000, pl.DataFrame(self.snaps),
                             name=str(first))
            self.snaps = []

    async def run(self, duration_s: float | None = None) -> ProxyStats:
        limits = httpx.Limits(max_connections=len(self.sources) * 2)
        async with httpx.AsyncClient(timeout=min(self.timeout, 5.0), limits=limits,
                                     headers={"User-Agent": self.ua}) as http:
            start = time.monotonic()
            next_t = start
            try:
                while duration_s is None or time.monotonic() - start < duration_s:
                    await asyncio.gather(*(self.fetch(http, n) for n in self.sources))
                    self.record(time.time())
                    self.stats.ticks += 1
                    if self.stats.ticks % self.flush_every == 0:
                        self.flush()
                    next_t += self.interval
                    delay = next_t - time.monotonic()
                    if delay < 0:
                        self.stats.late_ticks += 1
                        next_t = time.monotonic()
                    else:
                        await asyncio.sleep(delay)
            finally:
                self.flush()
        return self.stats


def summarize(df: pl.DataFrame, exchanges: list[str]) -> str:
    v = df.filter(pl.col("value").is_not_null())
    lines = [f"ticks {df.height}, published {v.height}"]
    if v.height:
        lines.append(f"proxy last {v['value'][-1]:,.2f}; median exchanges used "
                     f"{int(v['n_used'].median())}; median utilized depth "
                     f"{v['utilized_depth'].median():.3f} BTC; median spacing "
                     f"{v['spacing'].median():.5f}; median cap {v['cap'].median():.3f}")
        for e in exchanges:
            col = f"{e}_mid"
            if col in v.columns and v[col].null_count() < v.height:
                d = ((v[col] / v["raw"] - 1) * 1e4).drop_nulls()
                lag = v[f"{e}_lag_ms"].drop_nulls()
                lines.append(f"  {e:<10} mid - proxy: median {np.median(d):+6.2f} bp, "
                             f"sd {d.std():5.2f} bp; lag p50 {lag.median():.0f} ms")
    return "\n".join(lines)
