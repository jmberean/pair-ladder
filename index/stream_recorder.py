"""Streaming BRTI proxy: live WebSocket books, proxy computed on a fixed clock grid.

The proxy is computed every `sample_ms` at wall-clock multiples (x.000, x.200, ...), as
CF Benchmarks does (every 200 ms from streaming books). Rows go to table
brti_proxy_ws; every `snapshot_every_s` the trimmed books go to brti_books_ws.

The full proxy takes up to tens of ms in Python, too slow to rerun on each of the ~400
book updates a second. For a fast trading signal, `nowcast_ms` > 0 adds a cheap
nowcast: every nowcast_ms, if any book changed, the median of the fresh exchange mids
(each exchange's mid is stored too, so a better weighting can be fitted against the
full proxy later). Rows go to brti_nowcast_ws.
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
from recorder.shutdown import install_sigterm_stop
from recorder.store import Store


@dataclass
class StreamStats:
    ticks: int = 0
    published: int = 0
    failures: int = 0
    late_ticks: int = 0
    max_compute_ms: float = 0.0
    compute_ms_p50: float | None = None
    compute_ms_p95: float | None = None
    nowcasts: int = 0


class StreamRecorder:
    NOWCAST_MAX_AGE_S = 2.0

    def __init__(self, cfg: dict, store: Store, sample_ms: int = 200,
                 snapshot_every_s: int = 60, flush_every_s: int = 60,
                 nowcast_ms: int = 0) -> None:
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
        self.nowcast_ms = nowcast_ms
        self.now_rows: list[dict] = []
        self._mids: dict[str, tuple[int, float | None]] = {}   # name -> (updates, mid)
        self._compute_ms: list[float] = []
        self.stats = StreamStats()

    def sample(self, t: float) -> None:
        t0 = time.perf_counter()
        # Audit #27: `t` is the scheduled grid time. After a late wakeup the books are read later
        # than `t`, so the row also carries when it was computed; replays publish it from then on.
        avail = time.time()
        snap = snapshot_all(self.books, t, self.keep_within)
        res = self.proxy.compute(snap, t)
        row = {
            "calc_ms": int(round(t * 1000)),
            "avail_ms": int(round(avail * 1000)),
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
        ms = (time.perf_counter() - t0) * 1000
        self.stats.max_compute_ms = max(self.stats.max_compute_ms, ms)
        self._compute_ms.append(ms)

    def nowcast(self, t: float) -> dict | None:
        """Median of fresh exchange mids; mids are recomputed only for changed books."""
        mids = {}
        for name, lb in self.books.items():
            if not (lb.synced and lb.connected and lb.bids and lb.asks):
                continue
            if t - lb.as_of > self.NOWCAST_MAX_AGE_S:
                continue
            cached = self._mids.get(name)
            if cached is None or cached[0] != lb.updates:
                bb, ba = max(lb.bids), min(lb.asks)
                cached = (lb.updates, (bb + ba) / 2 if bb < ba else None)
                self._mids[name] = cached
            if cached[1] is not None:
                mids[name] = cached[1]
        if not mids:
            return None
        v = sorted(mids.values())
        n = len(v)
        med = v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2
        row = {"calc_ms": int(round(t * 1000)), "nowcast": med, "n": n}
        row.update({f"{k}_mid": mids.get(k) for k in self.books})
        return row

    async def _nowcast_loop(self, stop: asyncio.Event) -> None:
        last = -1
        while not stop.is_set():
            await asyncio.sleep(self.nowcast_ms / 1000)
            total = sum(lb.updates for lb in self.books.values())
            if total == last:
                continue
            last = total
            row = self.nowcast(time.time())
            if row is not None:
                self.now_rows.append(row)
                self.stats.nowcasts += 1

    def flush(self) -> None:
        if self.now_rows:
            first = self.now_rows[0]["calc_ms"]
            self.store.write("brti_nowcast_ws", first // 1000,
                             pl.DataFrame(self.now_rows, infer_schema_length=None),
                             name=str(first))
            self.now_rows = []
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
        # SIGTERM ends the run through the same path as the duration (audit #36): the finally
        # below flushes what is in memory.
        remove_sigterm = install_sigterm_stop(stop)
        tasks = [asyncio.create_task(run_feed(s, self.books[s.name], self.ua, stop))
                 for s in self.specs]
        tasks += [asyncio.create_task(run_deep_supplement(self.books[n], url, parse,
                                                          self.deep_interval, self.ua, stop))
                  for n, (url, parse) in self.deep.items()]
        try:
            await asyncio.sleep(warmup_s)
            if self.nowcast_ms > 0:
                tasks.append(asyncio.create_task(self._nowcast_loop(stop)))
            start = time.time()
            step = self.sample_ms  # integer ms: adding a float 0.2 s drifts off the grid
            next_ms = (int(time.time() * 1000) // step + 1) * step
            last_flush = time.time()
            while (not stop.is_set()
                   and (duration_s is None or time.time() - start < duration_s)):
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
            if self._compute_ms:
                c = sorted(self._compute_ms)
                self.stats.compute_ms_p50 = round(c[len(c) // 2], 3)
                self.stats.compute_ms_p95 = round(c[int(len(c) * 0.95)], 3)
        finally:
            remove_sigterm()
            stop.set()
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            self.flush()
        return self.stats
