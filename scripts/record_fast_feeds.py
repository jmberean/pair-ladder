"""Record best bid/ask of BTC on venues we don't yet watch, for the lead-lag test vs the
Polymarket US BTC 5m book (does any public feed move before the book?).

Public WebSocket streams only, no keys: Binance.US (BTC-USDT, BTC-USD) and the Coinbase Exchange
ticker (faster than the Advanced Trade feed we already record?).
Writes one JSON line per update, {"f": feed, "r": local receive ms, "e": exchange ms or null,
"b": bid, "a": ask}, to data/fastfeeds/date=YYYY-MM-DD/HH.jsonl.gz (local receive time, UTC).

    uv run python scripts/record_fast_feeds.py [--duration 3600]
"""
from __future__ import annotations

import argparse
import asyncio
import gzip
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import websockets

ROOT = Path(__file__).resolve().parents[1] / "data" / "fastfeeds"
log = logging.getLogger("fastfeeds")


class Sink:
    def __init__(self) -> None:
        self.key = None
        self.fh = None
        self.n: dict[str, int] = {}

    def write(self, feed: str, e_ms, bid, ask) -> None:
        r = time.time_ns() // 1_000_000
        if bid is None or ask is None:
            return
        now = datetime.now(UTC)
        key = (now.strftime("%Y-%m-%d"), now.strftime("%H"))
        if key != self.key:
            if self.fh:
                self.fh.close()
            d = ROOT / f"date={key[0]}"
            d.mkdir(parents=True, exist_ok=True)
            self.fh = gzip.open(d / f"{key[1]}.jsonl.gz", "at")  # noqa: SIM115
            self.key = key
        self.fh.write(json.dumps({"f": feed, "r": r, "e": e_ms, "b": float(bid), "a": float(ask)})
                      + "\n")
        self.n[feed] = self.n.get(feed, 0) + 1

    def flush(self) -> None:
        if self.fh:
            self.fh.flush()

    def close(self) -> None:
        if self.fh:
            self.fh.close()
            self.fh = None


SINK = Sink()


def binance(feed: str, url: str):
    async def handle(ws):
        async for m in ws:
            d = json.loads(m)
            d = d.get("data", d)
            SINK.write(feed, d.get("T") or d.get("E"), d.get("b"), d.get("a"))
    return url, None, handle


def okx(feed: str, inst: str):
    sub = {"op": "subscribe", "args": [{"channel": "bbo-tbt", "instId": inst}]}

    async def handle(ws):
        async for m in ws:
            d = json.loads(m)
            for x in d.get("data", []):
                b, a = x.get("bids") or [[None]], x.get("asks") or [[None]]
                SINK.write(feed, int(x["ts"]), b[0][0], a[0][0])
    return "wss://ws.okx.com:8443/ws/v5/public", sub, handle


def bybit(feed: str, cat: str):
    sub = {"op": "subscribe", "args": ["orderbook.1.BTCUSDT"]}

    async def handle(ws):
        async for m in ws:
            d = json.loads(m)
            x = d.get("data")
            if not x:
                continue
            b, a = x.get("b") or [], x.get("a") or []
            # orderbook.1 sends the full top level on snapshot and on each change
            if b and a:
                SINK.write(feed, d.get("cts") or d.get("ts"), b[0][0], a[0][0])
    return f"wss://stream.bybit.com/v5/public/{cat}", sub, handle


def deribit(feed: str):
    sub = {"jsonrpc": "2.0", "id": 1, "method": "public/subscribe",
           "params": {"channels": ["quote.BTC-PERPETUAL"]}}

    async def handle(ws):
        async for m in ws:
            x = json.loads(m).get("params", {}).get("data")
            if x:
                SINK.write(feed, x.get("timestamp"), x.get("best_bid_price"),
                           x.get("best_ask_price"))
    return "wss://www.deribit.com/ws/api/v2", sub, handle


def coinbase_exch(feed: str):
    # Coinbase Exchange (not Advanced Trade) ticker: one message per match, with best bid/ask
    sub = {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]}

    async def handle(ws):
        async for m in ws:
            x = json.loads(m)
            if x.get("type") == "ticker":
                t = x.get("time")
                e = (int(datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp() * 1000)
                     if t else None)
                SINK.write(feed, e, x.get("best_bid"), x.get("best_ask"))
    return "wss://ws-feed.exchange.coinbase.com", sub, handle


# Venues whose terms list the US as restricted (Binance, OKX, Bybit, Deribit) are left out
# on purpose (user decision, Dec 9): only US-accessible public feeds.
FEEDS = {
    "binanceus_spot": binance("binanceus_spot", "wss://stream.binance.us:9443/ws/btcusdt@bookTicker"),
    "binanceus_usd": binance("binanceus_usd", "wss://stream.binance.us:9443/ws/btcusd@bookTicker"),
    "coinbase_exch": coinbase_exch("coinbase_exch"),
}


async def run_feed(name: str, deadline: float) -> None:
    url, sub, handle = FEEDS[name]
    fails = 0
    while time.time() < deadline:
        try:
            async with websockets.connect(url, open_timeout=10, ping_interval=20,
                                          max_size=2**22) as ws:
                if sub:
                    await ws.send(json.dumps(sub))
                log.info("%s connected", name)
                fails = 0
                await asyncio.wait_for(handle(ws), timeout=max(deadline - time.time(), 1))
        except TimeoutError:
            if time.time() >= deadline:
                return
            log.warning("%s timeout", name)
        except Exception as e:  # noqa: BLE001
            log.warning("%s: %r", name, e)
        fails += 1
        if fails >= 5 and SINK.n.get(name, 0) == 0:
            log.warning("%s gave up: never received data (geo-blocked?)", name)
            return
        await asyncio.sleep(min(2 * fails, 30))


async def main(duration: float) -> None:
    deadline = time.time() + duration
    tasks = [asyncio.create_task(run_feed(n, deadline)) for n in FEEDS]

    async def report():
        while time.time() < deadline:
            await asyncio.sleep(60)
            SINK.flush()
            log.info("updates so far: %s", SINK.n)
    tasks.append(asyncio.create_task(report()))
    await asyncio.gather(*tasks, return_exceptions=True)
    SINK.close()
    log.info("done: %s", SINK.n)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--duration", type=float, default=3600)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main(a.duration))
