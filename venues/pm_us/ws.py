"""Polymarket US WebSockets: private (orders, positions, balances) and markets (books, trades).

Handshake: the same three auth headers as REST, signing "GET" and the WebSocket path.
Subscribe: {"subscribe": {"requestId", "subscriptionType", "marketSlugs"}} (SDK 2.4.1).
The server sends {"heartbeat": {}}; the docs give no reply format, so heartbeats are
counted and otherwise ignored. Messages are kept raw with receive times: field names on
the wire are VERIFY (the docs mix camelCase and snake_case).
"""

from __future__ import annotations

import asyncio
import calendar
import contextlib
import hashlib
import json
import logging
import re
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from websockets.asyncio.client import connect

from venues.pm_us.auth import Signer

log = logging.getLogger(__name__)

PRIVATE_PATH = "/v1/ws/private"


@dataclass
class PrivateStream:
    ws_base: str
    signer: Signer
    slugs: list[str]
    messages: list[tuple[float, dict]] = field(default_factory=list)
    heartbeats: int = 0
    connected: asyncio.Event = field(default_factory=asyncio.Event)
    error: str | None = None
    _task: asyncio.Task | None = None

    async def _run(self) -> None:
        headers = self.signer.headers("GET", PRIVATE_PATH)
        try:
            async with connect(self.ws_base + PRIVATE_PATH, additional_headers=headers,
                               open_timeout=10) as ws:
                for i, kind in enumerate(("SUBSCRIPTION_TYPE_ORDER",
                                          "SUBSCRIPTION_TYPE_POSITION",
                                          "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE")):
                    sub = {"requestId": f"pl-{i}", "subscriptionType": kind}
                    if kind != "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE" and self.slugs:
                        sub["marketSlugs"] = self.slugs
                    await ws.send(json.dumps({"subscribe": sub}))
                self.connected.set()
                async for raw in ws:
                    msg = json.loads(raw)
                    if "heartbeat" in msg:
                        self.heartbeats += 1
                        continue
                    self.messages.append((time.time(), msg))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # recorded for the probe report
            self.error = repr(e)
            self.connected.set()
            log.warning("private stream ended: %r", e)

    async def __aenter__(self) -> PrivateStream:
        self._task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.connected.wait(), 15)
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def mentions(self, order_id: str) -> list[tuple[float, dict]]:
        return [(t, m) for t, m in self.messages if order_id in json.dumps(m)]


# ---- markets WebSocket (keyed market data: books and trade prints) ----------------------

MARKETS_PATH = "/v1/ws/markets"
TRADE = "SUBSCRIPTION_TYPE_TRADE"
MARKET_DATA = "SUBSCRIPTION_TYPE_MARKET_DATA"
MAX_SLUGS_PER_SUB = 100  # "You can subscribe to a maximum of 100 markets per subscription."
# The venue closes a markets socket with 1001 "max connection age" 48 to 61 minutes after it
# opens (Dec 6 recorder log: 47.7 and 61.0 min). Every socket is replanned before 40 minutes.
ROTATE_AFTER_S = 40 * 60.0
MIN_ROTATION_LIFE_S = 60.0

Frame = Callable[[int, dict], None]   # (receive ms, message)
Event = Callable[[int, dict], None]   # (receive ms, connection event)


def subscribe_msg(request_id: str, kind: str, slugs: list[str]) -> dict:
    """camelCase and string enums, as on the markets page and in SDK 2.4.1. The overview
    page shows snake_case with numeric enums instead: VERIFY on the first live run."""
    return {"subscribe": {"requestId": request_id, "subscriptionType": kind,
                          "marketSlugs": list(slugs)}}


def unsubscribe_msg(request_id: str) -> dict:
    """Only the overview page documents this (snake_case there). VERIFY."""
    return {"unsubscribe": {"requestId": request_id}}


class Stalled(RuntimeError):
    pass


_TS = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.(\d{1,9}))?Z")


def _ts_ns(value: object) -> int | None:
    """RFC 3339 UTC timestamp as integer nanoseconds (the wire uses 0 to 9 fraction digits)."""
    m = _TS.fullmatch(value) if isinstance(value, str) else None
    if m is None:
        return None
    y, mo, d, h, mi, s = (int(x) for x in m.groups()[:6])
    frac = int((m.group(7) or "").ljust(9, "0"))
    return calendar.timegm((y, mo, d, h, mi, s, 0, 0, 0)) * 1_000_000_000 + frac


FORWARD, DUPLICATE, STALE = "forward", "duplicate", "stale"


class FrameDedupe:
    """Merges the copies of each update that several connections deliver (plan 7.1).

    For every update, the merged stream carries as many copies as the connection that saw
    the most of them: a copy from a connection is forwarded when no connection has yet
    delivered that many. One update therefore reaches the consumer once, while a frame that
    a single connection repeats still arrives repeated, as it would on one socket.

    Market data also carries the venue's transactTime. A frame older than the last one
    forwarded for its market is dropped whichever connection sent it, so a late copy can not
    put an older book back over a newer one. Trades are keyed by trade id and state: a
    change of state (for example a bust) is a new event about the same print.
    """

    def __init__(self, window_s: float = 300.0, max_keys: int = 200_000) -> None:
        self.window_ms = window_s * 1000.0
        self.max_keys = max_keys
        # key -> [copies forwarded, {connection: copies seen}, last touch (ms)]
        self._seen: OrderedDict[tuple, list] = OrderedDict()
        self._last_ts: dict[str, int] = {}

    @staticmethod
    def identity(msg: dict) -> tuple[tuple, str | None, int | None]:
        """Key of one update, its market and its venue time (ns) where the frame has them."""
        digest = hashlib.blake2b(
            json.dumps(msg, sort_keys=True, separators=(",", ":"), default=str).encode(),
            digest_size=16).digest()
        body = msg.get("marketData", msg.get("market_data"))
        if isinstance(body, dict):
            slug = body.get("marketSlug", body.get("market_slug"))
            raw_ts = body.get("transactTime", body.get("transact_time",
                                                        msg.get("transactTime")))
            ts = _ts_ns(raw_ts)
            return ("md", slug, ts, digest), slug, ts
        trade = msg.get("trade")
        if isinstance(trade, dict) and trade.get("id"):
            return ("trade", trade.get("marketSlug"), trade["id"], trade.get("state")), None, None
        return ("raw", digest), None, None

    def offer(self, conn: int, recv_ms: int, msg: dict) -> str:
        """FORWARD, DUPLICATE or STALE for a frame that connection `conn` delivered."""
        key, slug, ts = self.identity(msg)
        last = self._last_ts.get(slug) if slug is not None and ts is not None else None
        if last is not None and ts < last:
            return STALE
        self._evict(recv_ms)
        ent = self._seen.get(key)
        if ent is None:
            ent = [0, {}, recv_ms]
            self._seen[key] = ent
        else:
            self._seen.move_to_end(key)
        ent[2] = recv_ms
        n = ent[1].get(conn, 0) + 1
        ent[1][conn] = n
        if n <= ent[0]:
            return DUPLICATE
        ent[0] = n
        if slug is not None and ts is not None:
            self._last_ts[slug] = ts if last is None else max(ts, last)
        return FORWARD

    def _evict(self, now_ms: int) -> None:
        while self._seen:
            _, ent = next(iter(self._seen.items()))
            if now_ms - ent[2] <= self.window_ms and len(self._seen) < self.max_keys:
                break
            self._seen.popitem(last=False)


@dataclass
class StreamStats:
    connects: int = 0
    disconnects: int = 0
    frames: int = 0
    heartbeats: int = 0
    bad_frames: int = 0
    down_s: float = 0.0      # time with no live connection, after the first connect
    last_error: str | None = None
    live: int = 0            # connections open now
    rotations: int = 0       # planned reconnects before the venue's max age
    duplicate_frames: int = 0  # copies of an update already forwarded from another connection
    stale_frames: int = 0    # market data older than the last forwarded for its market


class MarketStream:
    """Markets socket that survives disconnects.

    Subscriptions are kept here; every (re)connect signs a fresh handshake (timestamps
    are only valid for 30 s) and resends all of them. A connection that delivers no
    frame, heartbeats included, for `stall_s` is dropped and reopened. Connection events
    go to `on_event` so a recording can account for every gap.

    `connections` (default 2, plan 7.1) keeps that many sockets open with the same
    subscriptions. Each socket is replanned before `rotate_after_s`, and the sockets are
    offset by a share of that period, so they never reach the venue's age limit together
    and a 1001 close on one leaves the other feeding. Copies of an update are merged by
    FrameDedupe before `on_frame` sees them. connections=1 is the single socket with no
    rotation and no merging.
    """

    def __init__(self, ws_base: str, signer: Signer, on_frame: Frame, on_event: Event, *,
                 stall_s: float = 60.0, max_backoff_s: float = 30.0,
                 connections: int = 2, rotate_after_s: float = ROTATE_AFTER_S,
                 dedupe_window_s: float = 300.0) -> None:
        if connections < 1:
            raise ValueError("connections must be at least 1")
        if rotate_after_s <= 0:
            raise ValueError("rotate_after_s must be positive")
        self.url = ws_base + MARKETS_PATH
        self.signer = signer
        self.on_frame, self.on_event = on_frame, on_event
        self.stall_s, self.max_backoff_s = stall_s, max_backoff_s
        self.connections = connections
        self.rotate_after_s = rotate_after_s
        self.subs: dict[str, tuple[str, tuple[str, ...]]] = {}
        self.stats = StreamStats()
        self._ws: dict[int, Any] = {}          # live sockets by slot
        self._deadline: dict[int, float] = {}  # live slot -> monotonic time of its replan
        self._lock = asyncio.Lock()
        self._seq = 0
        self._down_since: float | None = None
        self._dedupe = FrameDedupe(dedupe_window_s) if connections > 1 else None

    @staticmethod
    def _now_ms() -> int:
        return int(time.time() * 1000)

    async def _send(self, msg: dict) -> None:
        for ws in list(self._ws.values()):
            with contextlib.suppress(Exception):  # a dead socket is handled by its reader
                await ws.send(json.dumps(msg))

    async def add(self, kind: str, slugs: list[str]) -> list[str]:
        rids = []
        async with self._lock:
            for i in range(0, len(slugs), MAX_SLUGS_PER_SUB):
                self._seq += 1
                rid = f"pl-{'t' if kind == TRADE else 'b'}-{self._seq}"
                chunk = tuple(slugs[i:i + MAX_SLUGS_PER_SUB])
                self.subs[rid] = (kind, chunk)
                rids.append(rid)
                await self._send(subscribe_msg(rid, kind, list(chunk)))
                self.on_event(self._now_ms(), {"event": "subscribe", "request_id": rid,
                                               "kind": kind, "slugs": list(chunk)})
        return rids

    async def remove(self, rid: str) -> None:
        async with self._lock:
            if self.subs.pop(rid, None) is None:
                return
            await self._send(unsubscribe_msg(rid))
            self.on_event(self._now_ms(), {"event": "unsubscribe", "request_id": rid})

    async def run(self) -> None:
        """Run until cancelled."""
        try:
            if self.connections == 1:
                await self._slot(0)
            else:
                slots = [asyncio.create_task(self._slot(i)) for i in range(self.connections)]
                try:
                    await asyncio.gather(*slots)
                finally:
                    for t in slots:
                        t.cancel()
                    await asyncio.gather(*slots, return_exceptions=True)
        finally:
            if self._down_since is not None:
                self.stats.down_s += time.time() - self._down_since
                self._down_since = None

    async def _slot(self, conn: int) -> None:
        """One socket, reopened for as long as the stream runs."""
        backoff = 0.5
        while True:
            opened = time.monotonic()
            reason, planned, up = "closed", False, False
            try:
                headers = self.signer.headers("GET", MARKETS_PATH)
                async with connect(self.url, additional_headers=headers, open_timeout=10,
                                   max_size=2**23) as ws:
                    async with self._lock:
                        for rid, (kind, slugs) in self.subs.items():
                            await ws.send(json.dumps(subscribe_msg(rid, kind, list(slugs))))
                        self._ws[conn] = ws
                    up = True
                    rotate_at = self._plan_rotation(conn, time.monotonic())
                    if rotate_at is not None:
                        self._deadline[conn] = rotate_at
                    self._up(conn)
                    if await self._read(ws, conn, rotate_at):
                        reason = f"planned rotation after {self.rotate_after_s:.0f} s"
                        planned = True
            except Exception as e:
                reason = repr(e)
                self.stats.last_error = reason
                log.warning("markets socket %d: %s", conn, reason)
            finally:
                # Also runs on cancellation, with reason "closed".
                self._ws.pop(conn, None)
                self._deadline.pop(conn, None)
                if up:
                    self._down(conn, reason, planned)
            if planned:
                log.info("markets socket %d: %s, reconnecting", conn, reason)
                backoff = 0.5
                continue
            if time.monotonic() - opened > 60:
                backoff = 0.5
            await asyncio.sleep(backoff)
            backoff = min(self.max_backoff_s, backoff * 2)

    def _plan_rotation(self, conn: int, now: float) -> float | None:
        """Monotonic time at which a socket that opens now is replanned (plan 7.1).

        With no other socket live, slot i of n takes i+1 shares of the period for its first
        life, so the slots start out of phase. With another socket live, it takes the
        deadline nearest half a share from that one. Every life is at most rotate_after_s,
        inside the venue's 48-minute minimum.
        """
        if self.connections == 1:
            return None
        period, n = self.rotate_after_s, self.connections
        others = [d for c, d in self._deadline.items() if c != conn]
        if not others:
            return now + period * (conn + 1) / n
        step = period / n
        lo, hi = now + min(MIN_ROTATION_LIFE_S, period / 4), now + period
        options = [d + m * step for d in others for m in range(-n, n + 1)]
        ok = [c for c in options if lo <= c <= hi]
        if not ok:
            return now + period
        return max(ok, key=lambda c: (min(abs(c - d) for d in others), c))

    def _up(self, conn: int) -> None:
        self.stats.connects += 1
        self.stats.live = len(self._ws)
        if self._down_since is not None:
            self.stats.down_s += time.time() - self._down_since
            self._down_since = None
        log.info("markets socket %d open (%d live)", conn, len(self._ws))
        self.on_event(self._now_ms(), {"event": "connected", "subs": len(self.subs),
                                       "conn": conn, "live": len(self._ws)})

    def _down(self, conn: int, reason: str, planned: bool) -> None:
        self.stats.disconnects += 1
        if planned:
            self.stats.rotations += 1
        self.stats.live = len(self._ws)
        if not self._ws and self._down_since is None:
            self._down_since = time.time()  # wall clock, so time asleep counts as down
        self.on_event(self._now_ms(), {"event": "disconnected", "reason": reason,
                                       "conn": conn, "live": len(self._ws),
                                       "planned": planned})

    async def _read(self, ws, conn: int, rotate_at: float | None) -> bool:
        """Read until the socket fails (raises), stalls (raises Stalled), or is due for its
        planned replacement (returns True)."""
        while True:
            timeout, due = self.stall_s, False
            if rotate_at is not None:
                left = rotate_at - time.monotonic()
                if left <= 0:
                    return True
                if left < timeout:
                    timeout, due = left, True    # the wait ends at the replan, not a stall
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout)
            except TimeoutError as e:
                if due:
                    return True
                raise Stalled(f"no frame for {self.stall_s:.0f} s") from e
            recv_ms = self._now_ms()
            self.stats.frames += 1
            try:
                msg = json.loads(raw)
            except ValueError:
                self.stats.bad_frames += 1
                continue
            if not isinstance(msg, dict):
                self.stats.bad_frames += 1
                continue
            if "heartbeat" in msg:
                self.stats.heartbeats += 1
                continue
            self._deliver(conn, recv_ms, msg)

    def _deliver(self, conn: int, recv_ms: int, msg: dict) -> None:
        if self._dedupe is None:
            self.on_frame(recv_ms, msg)
            return
        verdict = self._dedupe.offer(conn, recv_ms, msg)
        if verdict == FORWARD:
            self.on_frame(recv_ms, msg)
        elif verdict == DUPLICATE:
            self.stats.duplicate_frames += 1
        else:
            self.stats.stale_frames += 1


# ---- passive private recorder (pilot capture) ---------------------------------------------


class FeedCallbackError(RuntimeError):
    """A recorder callback raised (for example a failed durable write). The feed stops: a
    callback failure is never retried away as a socket problem."""


def _deliver(fn: Callable[..., None], *args: Any) -> None:
    try:
        fn(*args)
    except Exception as e:
        raise FeedCallbackError(f"{type(e).__name__}: {e}") from e


class PrivateFeed:
    """Records every private-socket frame, raw, and reconnects. It drives no decision.

    Orders, positions and balances are subscribed for all markets. Frames are handed over as
    received (`on_frame(receive time, raw text)`), so the record holds the venue's bytes, not
    a re-encoding. Connection events go to `on_event`. A failure here never reaches the
    trading path: the app reads its fills from REST reconciliation as before.

    The venue sends no heartbeat when nothing trades, so a quiet account looks silent for
    long stretches. A protocol ping goes out every `ping_s` and a pong counts as liveness,
    the same as a frame (M18). The socket is replaced only when neither arrives for
    `stall_s`; a venue that never answers pings is still caught at `stall_s`.
    """

    def __init__(self, ws_base: str, signer: Signer, on_frame: Callable[[float, str], None],
                 on_event: Callable[[float, dict], None], *, stall_s: float = 60.0,
                 max_backoff_s: float = 30.0, ping_s: float = 20.0) -> None:
        self.url = ws_base + PRIVATE_PATH
        self.signer = signer
        self.on_frame, self.on_event = on_frame, on_event
        self.stall_s, self.max_backoff_s = stall_s, max_backoff_s
        self.ping_s = ping_s
        self.frames = 0
        self.pongs = 0
        self.connects = 0
        self.disconnects = 0
        self.last_error: str | None = None
        self.live = False
        self._alive = 0.0   # monotonic time of the last frame or pong on this socket

    async def _subscribe(self, ws) -> None:
        for i, kind in enumerate(("SUBSCRIPTION_TYPE_ORDER", "SUBSCRIPTION_TYPE_POSITION",
                                  "SUBSCRIPTION_TYPE_ACCOUNT_BALANCE")):
            await ws.send(json.dumps({"subscribe": {"requestId": f"pl-rec-{i}",
                                                    "subscriptionType": kind}}))

    async def _keepalive(self, ws) -> None:
        """A ping every `ping_s`; each pong is liveness. A pong that never comes is left to
        the stall timer in `_read`, which replaces the socket."""
        while True:
            await asyncio.sleep(self.ping_s)
            pong = await ws.ping()
            await pong
            self.pongs += 1
            self._alive = time.monotonic()

    async def _read(self, ws) -> None:
        """Hand over frames until the socket fails (raises) or is silent for `stall_s`."""
        keep = asyncio.create_task(self._keepalive(ws))
        try:
            while True:
                left = self.stall_s - (time.monotonic() - self._alive)
                if left <= 0:
                    raise Stalled(f"no frame or pong for {self.stall_s:g} s")
                try:
                    raw = await asyncio.wait_for(ws.recv(), left)
                except TimeoutError:
                    continue          # re-check: a pong may have arrived meanwhile
                self._alive = time.monotonic()
                self.frames += 1
                _deliver(self.on_frame, time.time(),
                         raw if isinstance(raw, str) else raw.decode("utf-8", "replace"))
        finally:
            keep.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await keep

    async def run(self) -> None:
        """Run until cancelled; reconnect with backoff after any failure or silence."""
        backoff = 0.5
        while True:
            opened = time.monotonic()
            reason = "closed"
            try:
                headers = self.signer.headers("GET", PRIVATE_PATH)
                # The library's keepalive is off: its pongs are not visible to us, and the
                # pings in `_keepalive` are the liveness signal.
                async with connect(self.url, additional_headers=headers, open_timeout=10,
                                   max_size=2**23, ping_interval=None) as ws:
                    await self._subscribe(ws)
                    self.connects += 1
                    self.live = True
                    self._alive = time.monotonic()
                    _deliver(self.on_event, time.time(),
                             {"event": "connected", "connects": self.connects})
                    await self._read(ws)
            except asyncio.CancelledError:
                self.live = False
                raise
            except FeedCallbackError:
                self.live = False
                raise
            except Exception as e:   # a dropped or silent socket: record it and come back
                reason = f"{type(e).__name__}: {e}"[:300]
                self.last_error = reason
            finally:
                if self.live:
                    self.live = False
                    self.disconnects += 1
                    _deliver(self.on_event, time.time(),
                             {"event": "disconnected", "reason": reason})
            if time.monotonic() - opened > 60:
                backoff = 0.5
            await asyncio.sleep(backoff)
            backoff = min(self.max_backoff_s, backoff * 2)
