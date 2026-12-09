"""Fast top-of-book ticks for the live nowcast (Dec 9 lead-lag test,
`reports/fastfeed_leadlag_20261209.txt`).

Our seven-exchange median nowcast shows ~1/6 of a 2.65c venue jump at the jump; the Coinbase
Exchange ticker and Binance.US book ticker show about half, and nearly all of it by +250 ms.
These two public streams (no keys; US-accessible) run beside the index books and feed a
composite: each feed's mid carried onto the median nowcast's level by a slow log offset
(time constant `tau_s`), averaged over the fresh feeds. Levels come from the index; moves come
from the fast feeds. Venues whose terms restrict the US (Binance, OKX, Bybit, Deribit) are
not used.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections.abc import Callable

import websockets

log = logging.getLogger(__name__)

MAX_AGE_S = 2.0       # a feed older than this drops out of the composite
TAU_S = 60.0          # level offset time constant


def _coinbase(m: dict) -> float | None:
    if m.get("type") != "ticker":
        return None
    b, a = m.get("best_bid"), m.get("best_ask")
    return (float(b) + float(a)) / 2 if b and a else None


def _binance(m: dict) -> float | None:
    b, a = m.get("b"), m.get("a")
    return (float(b) + float(a)) / 2 if b and a else None


FEEDS: dict[str, tuple[str, dict | None, Callable[[dict], float | None]]] = {
    "coinbase_exch": ("wss://ws-feed.exchange.coinbase.com",
                      {"type": "subscribe", "product_ids": ["BTC-USD"], "channels": ["ticker"]},
                      _coinbase),
    "binanceus": ("wss://stream.binance.us:9443/ws/btcusd@bookTicker", None, _binance),
}


class FastTicks:
    def __init__(self, tau_s: float = TAU_S, max_age_s: float = MAX_AGE_S) -> None:
        self.tau_s, self.max_age_s = tau_s, max_age_s
        self.mids: dict[str, tuple[float, float]] = {}      # name -> (recv t, mid)
        self.offsets: dict[str, tuple[float, float]] = {}   # name -> (t, log offset)
        self.updates = 0

    def on_tick(self, name: str, t: float, mid: float) -> None:
        if mid > 0 and math.isfinite(mid):
            self.mids[name] = (t, mid)
            self.updates += 1

    def fresh(self, name: str, t: float) -> float | None:
        x = self.mids.get(name)
        return x[1] if x is not None and t - x[0] <= self.max_age_s else None

    def composite(self, t: float, anchor: float | None) -> float | None:
        """Mean of the fresh feeds' mids carried onto `anchor`'s level (see module doc). Each
        call moves the offsets toward the anchor; None before any offset exists."""
        vals = []
        for name in FEEDS:
            mid = self.fresh(name, t)
            if mid is None:
                continue
            target = None if anchor is None or anchor <= 0 else math.log(anchor) - math.log(mid)
            prev = self.offsets.get(name)
            if prev is None:
                if target is None:
                    continue
                o = target
            else:
                o = prev[1]
                if target is not None:
                    a = 1.0 - math.exp(-max(t - prev[0], 0.0) / self.tau_s)
                    o += a * (target - o)
            self.offsets[name] = (t, o)
            vals.append(mid * math.exp(o))
        return sum(vals) / len(vals) if vals else None

    async def run_one(self, name: str, stop: asyncio.Event) -> None:
        url, sub, parse = FEEDS[name]
        fails = 0
        while not stop.is_set():
            try:
                async with websockets.connect(url, open_timeout=10, ping_interval=20) as ws:
                    if sub:
                        await ws.send(json.dumps(sub))
                    fails = 0
                    async for raw in ws:
                        if stop.is_set():
                            return
                        with contextlib.suppress(ValueError, TypeError, KeyError):
                            mid = parse(json.loads(raw))
                            if mid is not None:
                                self.on_tick(name, time.time(), mid)
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - a dead fast feed only drops out
                log.warning("fast feed %s: %r", name, e)
            fails += 1
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), timeout=min(2 * fails, 30))

    def tasks(self, stop: asyncio.Event) -> list[asyncio.Task]:
        return [asyncio.create_task(self.run_one(n, stop)) for n in FEEDS]

