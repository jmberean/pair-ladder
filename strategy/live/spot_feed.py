"""Coinbase spot for one coin as the live app's index feed (alt products: ETH, SOL, XRP).

The BTC app reads its index through `IndexFeed` (the in-process BRTI proxy). For the alt
Up/Down markets there is no index proxy yet, so this feed stands in with the same read
interface, built from the coin's Coinbase public ticker (best bid and ask, sent
on every trade) and the 1 s heartbeats channel:

  i_hat       the latest Coinbase mid
  prints      the mid at each whole second (the "settlement grid" the model reads; a proxy
              with a basis to the coin's CF index, which is why alt runs skip the K match)
  sigma       EWMA of overlapping `ret_s`-second log returns of the prints
  residuals   print minus the nowcast just before it: zero by construction (no second source
              to check against), so kill switch 3 cannot trip on an alt
  staleness   prints stop when the connection is quiet for `stall_s`; the spot side counts any
              frame (ticker or heartbeat) so a coin that does not trade is not "stale"

With `model_weight = 0` the app centres quotes on the venue mid and uses this feed for the
spot-move shift between book frames, delta, volatility and the spot-shock pull.
Gemini review round 5 (docs/results/gemini_review_assessment_20261207.md).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import statistics
import time
from collections import deque
from dataclasses import dataclass

log = logging.getLogger(__name__)

COINBASE_WS = "wss://advanced-trade-ws.coinbase.com"


@dataclass
class _Conn:
    """Connection state, shaped like an exchange book for the app's snapshot."""

    connected: bool = False
    synced: bool = False
    updates: int = 0


class SpotFeed:
    def __init__(self, product_id: str, *, ws_url: str = COINBASE_WS, ret_s: int = 5,
                 halflife_s: float = 300.0, keep_s: int = 1800, stall_s: float = 30.0) -> None:
        self.product_id = product_id
        self.ws_url = ws_url
        self.ret_s, self.halflife_s, self.keep_s, self.stall_s = ret_s, halflife_s, keep_s, stall_s
        self.prints: dict[int, float] = {}
        self.var_ewma: float | None = None
        self.n_ret = 0
        self.resid_bp: deque[float] = deque(maxlen=120)
        self.now_val: float | None = None   # latest mid
        self.now_t: float | None = None     # last frame of any kind (mid still current)
        self.tick_t: float | None = None    # last ticker frame
        self.now_hist: deque[tuple[float, float]] = deque(maxlen=4000)
        self.last_print_t: int | None = None
        self.books = {"coinbase": _Conn()}

    def configure(self, **_: object) -> None:
        """IndexFeed's HAR and Kalman options do not apply: EWMA volatility, raw mid."""

    # ---- state updates (separate so tests can drive them) ---------------------------------
    def on_tick(self, t: float, mid: float) -> None:
        self.now_val, self.now_t, self.tick_t = mid, t, t
        self.now_hist.append((t, mid))
        self.books["coinbase"].updates += 1

    def on_heartbeat(self, t: float) -> None:
        if self.now_val is not None:
            self.now_t = t

    def on_print(self, s: int, v: float) -> None:
        ih = self.i_hat()
        if ih is not None:
            self.resid_bp.append((v - ih) / v * 1e4)
        prev = self.prints.get(s - self.ret_s)
        if prev:
            x = math.log(v / prev) ** 2 / self.ret_s
            a = 1.0 - 0.5 ** (1.0 / self.halflife_s)
            self.var_ewma = x if self.var_ewma is None else (1 - a) * self.var_ewma + a * x
            self.n_ret += 1
        self.prints[s] = v
        self.last_print_t = s
        if s % 60 == 0:
            for k in [k for k in self.prints if k < s - self.keep_s]:
                del self.prints[k]

    def on_second(self, s: int, now: float) -> None:
        """Publish the whole-second print while the connection is alive."""
        if self.now_val is not None and self.now_t is not None and now - self.now_t <= 3.0:
            self.on_print(s, self.now_val)

    # ---- reads (IndexFeed's interface) ------------------------------------------------------
    def print_at(self, t: float) -> float | None:
        return self.prints.get(int(round(t)))

    def i_hat(self) -> float | None:
        if self.now_val is not None:
            return self.now_val
        return self.prints.get(self.last_print_t) if self.last_print_t is not None else None

    def sigma(self, floor_bp: float, cap_bp: float) -> float:
        bp = 1e4 * math.sqrt(self.var_ewma) if self.var_ewma else floor_bp
        return min(max(bp, floor_bp), cap_bp) * 1e-4

    def s_e_bp(self) -> float | None:
        r = list(self.resid_bp)[-60:]
        return statistics.pstdev(r) if len(r) >= 10 else None

    def last_resid_bp(self, n: int = 3) -> list[float]:
        return list(self.resid_bp)[-n:]

    def mean_prints(self, last: float, n: int = 60) -> float | None:
        vals = [self.prints.get(int(round(last)) - i) for i in range(n)]
        return None if any(v is None for v in vals) else sum(vals) / n

    def spot_mid(self) -> float | None:
        return self.now_val

    def move_bp(self, now: float, window_s: float) -> float | None:
        if self.now_val is None:
            return None
        old = next((v for t, v in self.now_hist if t >= now - window_s), None)
        return None if old is None else (self.now_val - old) / old * 1e4

    spot_move_bp = move_bp

    def staleness(self, now: float, index_max_s: float, spot_max_s: float) -> str | None:
        if self.last_print_t is None or now - self.last_print_t > index_max_s:
            return "index print stale"
        if self.now_t is None or now - self.now_t > spot_max_s:
            return "spot nowcast stale"
        return None

    # ---- the stream ---------------------------------------------------------------------------
    def on_message(self, msg: dict, t: float) -> None:
        ch = msg.get("channel")
        if ch == "heartbeats":
            self.on_heartbeat(t)
            return
        if ch != "ticker":
            return
        for ev in msg.get("events") or []:
            for k in ev.get("tickers") or []:
                if k.get("product_id") != self.product_id:
                    continue
                try:
                    bid, ask = float(k["best_bid"]), float(k["best_ask"])
                except (KeyError, TypeError, ValueError):
                    continue
                if bid > 0 and ask >= bid:
                    self.on_tick(t, (bid + ask) / 2)

    async def _clock(self) -> None:
        while True:
            now = time.time()
            await asyncio.sleep(math.floor(now) + 1 - now)
            s = int(round(time.time()))
            self.on_second(s, time.time())

    async def run(self) -> None:
        from websockets.asyncio.client import connect

        clock = asyncio.create_task(self._clock())
        subs = [{"type": "subscribe", "channel": "ticker", "product_ids": [self.product_id]},
                {"type": "subscribe", "channel": "heartbeats"}]
        backoff = 0.5
        conn = self.books["coinbase"]
        try:
            while True:
                opened = time.monotonic()
                try:
                    async with connect(self.ws_url, max_size=2**22, open_timeout=10) as ws:
                        for s in subs:
                            await ws.send(json.dumps(s))
                        conn.connected = conn.synced = True
                        while True:
                            raw = await asyncio.wait_for(ws.recv(), self.stall_s)
                            self.on_message(json.loads(raw), time.time())
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    log.warning("coinbase %s stream: %r", self.product_id, e)
                finally:
                    conn.connected = conn.synced = False
                if time.monotonic() - opened > 60:
                    backoff = 0.5
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 15.0)
        finally:
            clock.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await clock
