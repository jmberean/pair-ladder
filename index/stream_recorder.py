"""Streaming BRTI proxy: live WebSocket books, proxy computed on a fixed clock grid.

The proxy is computed every `sample_ms` at wall-clock multiples (x.000, x.200, ...), as
CF Benchmarks does (every 200 ms from streaming books). Rows go to table
brti_proxy_ws; every `snapshot_every_s` the trimmed books go to brti_books_ws.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from dataclasses import dataclass

import polars as pl

from index.brti import BrtiParams, BrtiProxy
from index.exchanges import PARSERS
from index.ws_feeds import (
    LiveBook,
    book_depth_reach,
    run_deep_supplement,
    run_feed,
    snapshot_all,
    specs,
)
from recorder.store import Store


@dataclass
class StreamStats:
    ticks: int = 0
    published: int = 0
    failures: int = 0
    late_ticks: int = 0
    max_compute_ms: float = 0.0


class StreamRecorder:
    def __init__(self, cfg: dict, store: Store, sample_ms: int = 200,
                 snapshot_every_s: int = 60, flush_every_s: int = 60) -> None:
        b = cfg["brti"]
        self.params = BrtiParams.from_config(cfg)
        self.proxy = BrtiProxy(self.params)
        self.keep_within = float(b["keep_within"])
        self.ua = cfg["http"]["user_agent"]
        self.store = store
        self.sample_ms = sample_ms
        self.snapshot_every_s = snapshot_every_s
        self.flush_every_s = flush_every_s
        self.specs = specs(int(b.get("ws_cryptocom_depth", 50)))
        self.last_health: dict[str, dict] = {}
        rest = b["exchanges"]
        self.deep = {n: (rest[n][0], PARSERS[rest[n][1]]) for n in b.get("ws_deep_rest", [])}
        self.deep_interval = float(b.get("ws_deep_interval_s", 1.0))
        self.books = {s.name: LiveBook(s.name) for s in self.specs}
        self.rows: list[dict] = []
        self.snaps: list[dict] = []
        self.stats = StreamStats()

    def sample(self, t: float) -> None:
        t0 = time.perf_counter()
        snap = snapshot_all(self.books, t, self.keep_within)
        res = self.proxy.compute(snap, t)
        row = {
            "calc_ms": int(round(t * 1000)),
            "value": res.value, "raw": res.raw, "n_used": len(res.used),
            "used": ",".join(res.used), "excluded": json.dumps(res.excluded, sort_keys=True),
            "cap": res.cap, "spacing": res.spacing, "utilized_depth": res.utilized_depth,
            "n_points": res.n_points,
        }
        for name, lb in self.books.items():
            b = snap[name]
            row[f"{name}_mid"] = b.mid if b is not None else None
            row[f"{name}_age_ms"] = int((t - lb.as_of) * 1000) if lb.as_of else None
        self.rows.append(row)
        self.stats.published += res.value is not None
        self.stats.failures += res.value is None
        if row["calc_ms"] % (self.snapshot_every_s * 1000) == 0:
            for name, b in snap.items():
                if b is not None:
                    self.snaps.append({
                        "calc_ms": row["calc_ms"], "exchange": name,
                        "bid_px": b.bids[:, 0].tolist(), "bid_sz": b.bids[:, 1].tolist(),
                        "ask_px": b.asks[:, 0].tolist(), "ask_sz": b.asks[:, 1].tolist(),
                    })
        self.stats.max_compute_ms = max(self.stats.max_compute_ms,
                                        (time.perf_counter() - t0) * 1000)

    def flush(self) -> None:
        if self.rows:
            first = self.rows[0]["calc_ms"]
            self.store.write("brti_proxy_ws", first // 1000,
                             pl.DataFrame(self.rows, infer_schema_length=None), name=str(first))
            self.rows = []
        if self.snaps:
            first = self.snaps[0]["calc_ms"]
            self.store.write("brti_books_ws", first // 1000, pl.DataFrame(self.snaps),
                             name=str(first))
            self.snaps = []

    def health(self) -> dict[str, dict]:
        out = {}
        for n, lb in self.books.items():
            b = lb.snapshot(time.time(), self.keep_within)
            reach = book_depth_reach(b) if b is not None else (None, None)
            out[n] = {"synced": lb.synced and lb.connected, "updates": lb.updates,
                      "deep": bool(lb.deep_bids or lb.deep_asks),
                      "resyncs": lb.resyncs, "levels": (len(lb.bids), len(lb.asks)),
                      "reach_pct": tuple(None if r is None else round(100 * r, 2)
                                         for r in reach)}
        return out

    async def run(self, duration_s: float | None = None, warmup_s: float = 5.0) -> StreamStats:
        stop = asyncio.Event()
        tasks = [asyncio.create_task(run_feed(s, self.books[s.name], self.ua, stop))
                 for s in self.specs]
        tasks += [asyncio.create_task(run_deep_supplement(self.books[n], url, parse,
                                                          self.deep_interval, self.ua, stop))
                  for n, (url, parse) in self.deep.items()]
        try:
            await asyncio.sleep(warmup_s)
            start = time.time()
            step = self.sample_ms  # integer ms: adding a float 0.2 s drifts off the grid
            next_ms = (int(time.time() * 1000) // step + 1) * step
            last_flush = time.time()
            while duration_s is None or time.time() - start < duration_s:
                await asyncio.sleep(max(0.0, next_ms / 1000 - time.time()))
                self.sample(next_ms / 1000)
                self.stats.ticks += 1
                if time.time() - last_flush >= self.flush_every_s:
                    self.flush()
                    last_flush = time.time()
                next_ms += step
                if time.time() * 1000 > next_ms:  # fell behind: skip, never burst
                    self.stats.late_ticks += 1
                    next_ms = (int(time.time() * 1000) // step + 1) * step
            self.last_health = self.health()
        finally:
            stop.set()
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            self.flush()
        return self.stats
