"""Leading-signal recorder (plan_v2.md 7.1 and E7): public data, no key.

  Coinbase Advanced Trade WebSocket: market_trades and ticker for BTC-USD (a BRTI
  constituent) and BIP-20DEC30-CDE (Coinbase Derivatives' US perpetual-style future,
  the plan's leading signal since Binance blocks the US).
  Kalshi KXBTC15M top of book: OFF by default (kalshi_enabled). Kalshi's Developer
  Agreement limits API use to "facilitating a member's own trading on the Exchange"
  (section 3) and prohibits collecting or storing API data for anything else (3.1) and
  "benchmarking or competitive purposes" (3.5). Polling it for a Polymarket US bot is
  not allowed; the code stays only for use as a Kalshi member trading on Kalshi.

Seen on the wire (2026-12-06, 342 BTC-USD trades against the preceding ticker): side
"BUY" traded at the bid 137 times and at the ask 6; "SELL" at the ask 91 and the bid 8.
So `side` is the resting (maker) order's side and the taker bought when it is "SELL".
Kalshi's book lists bids for Yes and No, best last; the Yes ask is 1 - best No bid.

Output under <data root>/signals/:
  raw/date=YYYY-MM-DD/HH.jsonl.gz       every Coinbase frame and Kalshi poll, as received
  coinbase/trades/date=.../<first_recv_ms>.parquet
  coinbase/ticker/date=.../<first_recv_ms>.parquet
  kalshi/book/date=.../<first_recv_ms>.parquet
Connection events (connected, disconnected, sequence gaps) go to the raw log.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import json
import logging
import time
from collections import defaultdict, deque
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

import httpx
import polars as pl
from websockets.asyncio.client import connect

from recorder.shutdown import install_sigterm_stop
from recorder.store import Store
from recorder.us_stream import iso_ns, num

log = logging.getLogger(__name__)

CB_TRADE = {"recv_ms": pl.Int64, "ts_ns": pl.Int64, "product": pl.String,
            "trade_id": pl.String, "price": pl.Float64, "size": pl.Float64,
            "side": pl.String, "taker_buys": pl.Boolean}
CB_TICKER = {"recv_ms": pl.Int64, "ts_ns": pl.Int64, "product": pl.String,
             "price": pl.Float64, "best_bid": pl.Float64, "best_ask": pl.Float64,
             "bid_qty": pl.Float64, "ask_qty": pl.Float64}
K_BOOK = {"recv_ms": pl.Int64, "ticker": pl.String, "close_ts": pl.Int64,
          "yes_bid": pl.Float64, "yes_bid_qty": pl.Float64, "yes_ask": pl.Float64,
          "yes_ask_qty": pl.Float64}


@dataclass(frozen=True)
class SignalParams:
    data_root: str
    coinbase_ws: str
    coinbase_products: tuple[str, ...]
    kalshi_api: str
    kalshi_series: str
    kalshi_poll_s: float
    kalshi_discover_s: float
    raw_flush_s: float
    flush_s: float
    stall_s: float
    user_agent: str
    kalshi_enabled: bool = False

    @classmethod
    def from_config(cls, cfg: dict) -> SignalParams:
        s = dict(cfg["signals"])
        s["coinbase_products"] = tuple(s["coinbase_products"])
        s["data_root"] = cfg["data"]["root"]
        return cls(**{k: s[k] for k in cls.__dataclass_fields__ if k in s})


@dataclass
class SignalStats:
    cb_frames: int = 0
    cb_trades: int = 0
    cb_dup_trades: int = 0
    cb_tickers: int = 0
    cb_seq_gaps: int = 0
    cb_connects: int = 0
    cb_disconnects: int = 0
    k_polls: int = 0
    k_errors: int = 0
    files: int = 0


def parse_cb(msg: dict, recv_ms: int) -> tuple[list[dict], list[dict]]:
    """(trade rows, ticker rows) from one Coinbase Advanced Trade frame."""
    trades, tickers = [], []
    ch = msg.get("channel")
    for ev in msg.get("events") or []:
        if ch == "market_trades":
            for t in ev.get("trades") or []:
                side = t.get("side")
                trades.append({"recv_ms": recv_ms, "ts_ns": iso_ns(t.get("time")),
                               "product": t.get("product_id"), "trade_id": t.get("trade_id"),
                               "price": num(t.get("price")), "size": num(t.get("size")),
                               "side": side,
                               "taker_buys": {"SELL": True, "BUY": False}.get(side)})
        elif ch == "ticker":
            for k in ev.get("tickers") or []:
                tickers.append({"recv_ms": recv_ms, "ts_ns": iso_ns(msg.get("timestamp")),
                                "product": k.get("product_id"), "price": num(k.get("price")),
                                "best_bid": num(k.get("best_bid")),
                                "best_ask": num(k.get("best_ask")),
                                "bid_qty": num(k.get("best_bid_quantity")),
                                "ask_qty": num(k.get("best_ask_quantity"))})
    return trades, tickers


def parse_kalshi_book(d: dict, ticker: str, close_ts: int, recv_ms: int) -> dict:
    ob = d.get("orderbook_fp") or {}
    yes = [(float(p), float(q)) for p, q in ob.get("yes_dollars") or []]
    no = [(float(p), float(q)) for p, q in ob.get("no_dollars") or []]
    by = max(yes) if yes else (None, None)
    bn = max(no) if no else (None, None)
    return {"recv_ms": recv_ms, "ticker": ticker, "close_ts": close_ts,
            "yes_bid": by[0], "yes_bid_qty": by[1],
            "yes_ask": round(1 - bn[0], 6) if bn[0] is not None else None,
            "yes_ask_qty": bn[1]}


class SignalRecorder:
    def __init__(self, p: SignalParams, http: httpx.AsyncClient) -> None:
        self.p, self.http = p, http
        self.root = Path(p.data_root)
        self.stats = SignalStats()
        self.raw: dict[tuple[str, str], list[str]] = defaultdict(list)
        self.bufs: dict[tuple[str, str], list[dict]] = defaultdict(list)
        self._seen: deque[tuple[str, str]] = deque(maxlen=50_000)
        self._seen_set: set[tuple[str, str]] = set()
        self._last_seq: int | None = None

    def _raw(self, recv_ms: int, rec: dict) -> None:
        dt = datetime.fromtimestamp(recv_ms / 1000, UTC)
        self.raw[(dt.strftime("%Y-%m-%d"), dt.strftime("%H"))].append(
            json.dumps({"recv_ms": recv_ms, **rec}, separators=(",", ":")))

    def on_cb(self, msg: dict, recv_ms: int) -> None:
        self.stats.cb_frames += 1
        self._raw(recv_ms, {"src": "coinbase", "msg": msg})
        seq = msg.get("sequence_num")
        if isinstance(seq, int):
            if self._last_seq is not None and seq != self._last_seq + 1:
                self.stats.cb_seq_gaps += 1
                self._raw(recv_ms, {"event": {"event": "seq_gap", "src": "coinbase",
                                              "from": self._last_seq, "to": seq}})
            self._last_seq = seq
        trades, tickers = parse_cb(msg, recv_ms)
        for t in trades:
            key = (t["product"], t["trade_id"])
            if key in self._seen_set:
                self.stats.cb_dup_trades += 1   # snapshot after a reconnect
                continue
            if len(self._seen) == self._seen.maxlen:
                self._seen_set.discard(self._seen[0])
            self._seen.append(key)
            self._seen_set.add(key)
            self.bufs[("coinbase", "trades")].append(t)
            self.stats.cb_trades += 1
        self.bufs[("coinbase", "ticker")] += tickers
        self.stats.cb_tickers += len(tickers)

    async def coinbase(self) -> None:
        backoff = 0.5
        subs = [{"type": "subscribe", "channel": ch,
                 "product_ids": list(self.p.coinbase_products)}
                for ch in ("market_trades", "ticker")]
        subs.append({"type": "subscribe", "channel": "heartbeats"})
        while True:
            opened = time.monotonic()
            try:
                async with connect(self.p.coinbase_ws, max_size=2**23, open_timeout=10) as ws:
                    for s in subs:
                        await ws.send(json.dumps(s))
                    self._last_seq = None    # sequence restarts per connection
                    self.stats.cb_connects += 1
                    self._raw(int(time.time() * 1000), {"event": {"event": "connected",
                                                                  "src": "coinbase"}})
                    while True:
                        raw = await asyncio.wait_for(ws.recv(), self.p.stall_s)
                        self.on_cb(json.loads(raw), int(time.time() * 1000))
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.stats.cb_disconnects += 1
                self._raw(int(time.time() * 1000), {"event": {"event": "disconnected",
                                                              "src": "coinbase",
                                                              "reason": repr(e)}})
                log.warning("coinbase stream: %r", e)
            if time.monotonic() - opened > 60:
                backoff = 0.5
            await asyncio.sleep(backoff)
            backoff = min(30.0, backoff * 2)

    async def kalshi(self) -> None:
        active: dict[str, int] = {}
        next_discover = 0.0
        while True:
            now = time.time()
            try:
                if now >= next_discover:
                    r = await self.http.get(f"{self.p.kalshi_api}/markets", params={
                        "series_ticker": self.p.kalshi_series, "status": "open", "limit": 20})
                    r.raise_for_status()
                    active = {}
                    for m in r.json().get("markets", []):
                        o = iso_ns(m.get("open_time")) or 0
                        c = iso_ns(m.get("close_time")) or 0
                        if o <= now * 1e9 < c:
                            active[m["ticker"]] = c // 10**9
                    next_discover = now + self.p.kalshi_discover_s
                for tk, close_ts in list(active.items()):
                    if now >= close_ts:
                        del active[tk]
                        next_discover = 0.0
                        continue
                    r = await self.http.get(f"{self.p.kalshi_api}/markets/{tk}/orderbook",
                                            params={"depth": 3})
                    recv = int(time.time() * 1000)
                    if r.status_code == 429:
                        self.stats.k_errors += 1
                        await asyncio.sleep(2.0)
                        continue
                    r.raise_for_status()
                    d = r.json()
                    self._raw(recv, {"src": "kalshi", "ticker": tk, "msg": d})
                    self.bufs[("kalshi", "book")].append(parse_kalshi_book(d, tk, close_ts,
                                                                          recv))
                    self.stats.k_polls += 1
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.stats.k_errors += 1
                log.warning("kalshi poll: %r", e)
                await asyncio.sleep(2.0)
            await asyncio.sleep(self.p.kalshi_poll_s)

    def flush_raw(self) -> None:
        for (day, hour), lines in self.raw.items():
            p = self.root / "signals" / "raw" / f"date={day}" / f"{hour}.jsonl.gz"
            p.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(p, "at") as f:
                f.write("\n".join(lines) + "\n")
        self.raw.clear()

    def flush_tables(self) -> None:
        schemas = {("coinbase", "trades"): CB_TRADE, ("coinbase", "ticker"): CB_TICKER,
                   ("kalshi", "book"): K_BOOK}
        for (src, table), rows in self.bufs.items():
            if not rows:
                continue
            first = min(r["recv_ms"] for r in rows)
            Store(self.root, src, venue="signals").write(
                table, first // 1000, pl.DataFrame(rows, schema=schemas[(src, table)]),
                name=str(first))
            self.stats.files += 1
        self.bufs.clear()

    async def run(self, duration_s: float | None = None) -> dict:
        t0 = time.time()
        # SIGTERM stops the run through the same path as the duration (audit #36): the finally
        # flushes the rows in memory, even if a feed task failed.
        stop = asyncio.Event()
        remove_sigterm = install_sigterm_stop(stop)
        tasks = [asyncio.create_task(self.coinbase())]
        if self.p.kalshi_enabled:
            tasks.append(asyncio.create_task(self.kalshi()))
        last_raw = last_tab = t0
        try:
            while not stop.is_set() and (duration_s is None or time.time() - t0 < duration_s):
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(stop.wait(), timeout=0.5)
                now = time.time()
                if now - last_raw >= self.p.raw_flush_s:
                    self.flush_raw()
                    last_raw = now
                if now - last_tab >= self.p.flush_s:
                    self.flush_tables()
                    last_tab = now
        finally:
            remove_sigterm()
            for t in tasks:
                t.cancel()
            for t in tasks:
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await t
            try:
                self.flush_raw()
            finally:
                self.flush_tables()
        return {"seconds": round(time.time() - t0, 1), **asdict(self.stats)}
