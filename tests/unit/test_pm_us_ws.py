"""Dual staggered markets sockets: failover, de-duplication and rotation (plan 7.1).

The venue is faked at the `connect` call: each socket is a queue the test fills by hand, so
the order and timing of every copy of every frame is exact.
"""

from __future__ import annotations

import asyncio
import base64
import calendar
import contextlib
import json

import pytest
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close

from venues.pm_us import ws as wsmod
from venues.pm_us.auth import Signer
from venues.pm_us.ws import (
    DUPLICATE,
    FORWARD,
    MARKET_DATA,
    ROTATE_AFTER_S,
    STALE,
    TRADE,
    FrameDedupe,
    MarketStream,
    _ts_ns,
)

SIGNER = Signer.from_secret("kid", base64.b64encode(bytes(range(32))).decode())
WS_BASE = "wss://markets.test"
T1 = "2026-12-06T18:55:16.000000001Z"
T2 = "2026-12-06T18:55:16.000000002Z"
T3 = "2026-12-06T18:55:17.5Z"
T4 = "2026-12-06T18:55:18Z"


# ---- a fake venue -------------------------------------------------------------------------

class FakeSocket:
    def __init__(self, url: str, headers: dict) -> None:
        self.url, self.headers = url, headers
        self.sent: list[dict] = []
        self.open = True
        self._inbox: asyncio.Queue = asyncio.Queue()

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def recv(self):
        item = await self._inbox.get()
        if isinstance(item, BaseException):
            raise item
        return item

    def push(self, msg: dict | str) -> None:
        self._inbox.put_nowait(msg if isinstance(msg, str) else json.dumps(msg))

    def close(self, code: int = 1001, reason: str = "max connection age") -> None:
        frame = Close(code, reason)
        exc_cls = ConnectionClosedOK if code in (1000, 1001) else ConnectionClosedError
        exc = exc_cls(frame, None)   # the venue closed; we sent nothing
        self._inbox.put_nowait(exc)

    def subscribed(self) -> list[str]:
        return [m["subscribe"]["requestId"] for m in self.sent if "subscribe" in m]


class _Opening:
    def __init__(self, venue: FakeVenue, url: str, headers: dict) -> None:
        self.venue, self.url, self.headers = venue, url, headers
        self.sock: FakeSocket | None = None

    async def __aenter__(self) -> FakeSocket:
        self.sock = FakeSocket(self.url, self.headers)
        self.venue.sockets.append(self.sock)
        return self.sock

    async def __aexit__(self, *exc: object) -> bool:
        if self.sock is not None:
            self.sock.open = False
        return False


class FakeVenue:
    def __init__(self) -> None:
        self.sockets: list[FakeSocket] = []

    def connect(self, url, additional_headers=None, open_timeout=None, max_size=None):
        return _Opening(self, url, additional_headers or {})


@pytest.fixture
def venue(monkeypatch) -> FakeVenue:
    v = FakeVenue()
    monkeypatch.setattr(wsmod, "connect", v.connect)
    return v


async def until(pred, timeout: float = 4.0) -> None:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not pred():
        if loop.time() > end:
            raise AssertionError("timed out waiting for condition")
        await asyncio.sleep(0.01)


class Harness:
    def __init__(self, **kw) -> None:
        self.frames: list[dict] = []
        self.events: list[dict] = []
        self.stream = MarketStream(WS_BASE, SIGNER, lambda t, m: self.frames.append(m),
                                   lambda t, e: self.events.append(e), **kw)
        self.task: asyncio.Task | None = None

    async def start(self, venue: FakeVenue, n_sockets: int) -> None:
        self.task = asyncio.create_task(self.stream.run())
        await until(lambda: len(venue.sockets) >= n_sockets)

    async def stop(self) -> None:
        if self.task:
            self.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.task

    def stamps(self, slug: str | None = None) -> list[str]:
        out = []
        for m in self.frames:
            md = m.get("marketData")
            if md and (slug is None or md["marketSlug"] == slug):
                out.append(md["transactTime"])
        return out

    def trades(self) -> list[dict]:
        return [m["trade"] for m in self.frames if "trade" in m]


def book(slug: str, ts: str, bid: str = "0.45", state: str = "MARKET_STATE_OPEN") -> dict:
    return {"requestId": "pl-b-1", "subscriptionType": MARKET_DATA, "marketData": {
        "marketSlug": slug,
        "bids": [{"px": {"value": bid, "currency": "USD"}, "qty": "10"}],
        "offers": [{"px": {"value": "0.47", "currency": "USD"}, "qty": "10"}],
        "state": state, "transactTime": ts}}


def trade(slug: str, tid: str, state: str = "TRADE_STATE_NEW") -> dict:
    return {"requestId": "pl-t-1", "subscriptionType": TRADE, "trade": {
        "marketSlug": slug, "id": tid, "state": state,
        "price": {"value": "0.5500", "currency": "USD"},
        "quantity": {"value": "4.0000", "currency": "USD"},
        "tradeTime": T1}}


HEARTBEAT = json.dumps({"heartbeat": {}})


# ---- timestamps and the dedupe rule (no sockets) ------------------------------------------

def test_transact_time_parses_to_nanoseconds_at_any_fraction_width():
    base = calendar.timegm((2026, 12, 6, 18, 55, 16, 0, 0, 0)) * 10**9
    assert _ts_ns("2026-12-06T18:55:16.656306635Z") == base + 656306635
    assert _ts_ns("2026-12-06T18:55:16.5Z") == base + 500_000_000
    assert _ts_ns("2026-12-06T18:55:16Z") == base
    assert _ts_ns("2026-12-06 18:55:16") is None and _ts_ns(None) is None


def test_dedupe_forwards_one_copy_and_a_repeat_from_one_socket_twice():
    d = FrameDedupe()
    assert d.offer(0, 1, book("a", T1)) == FORWARD
    assert d.offer(1, 2, book("a", T1)) == DUPLICATE       # the other socket's copy
    assert d.offer(0, 3, book("a", T1)) == FORWARD         # a real repeat from socket 0
    assert d.offer(1, 4, book("a", T1)) == DUPLICATE       # its second copy is the repeat


def test_dedupe_never_lets_an_older_market_data_frame_through():
    d = FrameDedupe()
    assert d.offer(0, 1, book("a", T2)) == FORWARD
    assert d.offer(1, 2, book("a", T1)) == STALE
    assert d.offer(1, 3, book("b", T1)) == FORWARD         # other markets are independent


def test_dedupe_keys_trades_by_id_and_state_and_raw_frames_by_content():
    d = FrameDedupe()
    assert d.offer(0, 1, trade("a", "x1")) == FORWARD
    assert d.offer(1, 2, trade("a", "x1")) == DUPLICATE
    assert d.offer(1, 3, trade("a", "x1", "TRADE_STATE_BUSTED")) == FORWARD
    err = {"request_id": "zz", "error": "unknown"}
    assert d.offer(0, 4, err) == FORWARD and d.offer(1, 5, err) == DUPLICATE


def test_planned_deadlines_are_staggered_by_half_a_period_and_never_exceed_it():
    s = MarketStream(WS_BASE, SIGNER, lambda t, m: None, lambda t, e: None,
                     connections=2, rotate_after_s=2400.0)
    now = 1000.0
    d0 = s._plan_rotation(0, now)
    assert d0 == pytest.approx(now + 1200.0)               # first life: 1 of 2 shares
    s._deadline[0] = d0
    d1 = s._plan_rotation(1, now)
    assert d1 - d0 == pytest.approx(1200.0)                # the other socket is half a period away
    s._deadline[1] = d1
    d0_next = s._plan_rotation(0, d0)                       # socket 0 replanned at its deadline
    assert d0_next - d1 == pytest.approx(1200.0)
    assert d0_next <= d0 + 2400.0 and d1 <= now + 2400.0
    assert ROTATE_AFTER_S < 47 * 60                         # inside the venue's 48-minute floor


def test_single_connection_has_no_rotation():
    s = MarketStream(WS_BASE, SIGNER, lambda t, m: None, lambda t, e: None, connections=1)
    assert s._plan_rotation(0, 0.0) is None
    with pytest.raises(ValueError):
        MarketStream(WS_BASE, SIGNER, lambda t, m: None, lambda t, e: None, connections=0)


# ---- two sockets against the fake venue ---------------------------------------------------

async def test_both_sockets_open_and_carry_every_subscription(venue):
    h = Harness(connections=2, rotate_after_s=3600)
    await h.start(venue, 2)
    try:
        await h.stream.add(MARKET_DATA, ["a", "b"])
        await h.stream.add(TRADE, ["a"])
        await until(lambda: all(len(s.subscribed()) == 2 for s in venue.sockets))
        assert all(s.url == WS_BASE + wsmod.MARKETS_PATH for s in venue.sockets)
        assert h.stream.stats.live == 2 and h.stream.stats.connects == 2
    finally:
        await h.stop()


async def test_copies_of_one_update_reach_the_consumer_once(venue):
    h = Harness(connections=2, rotate_after_s=3600)
    await h.start(venue, 2)
    s0, s1 = venue.sockets[:2]
    try:
        s0.push(book("a", T1))
        s1.push(book("a", T1))
        s1.push(trade("a", "x1"))
        s0.push(trade("a", "x1"))
        s0.push(HEARTBEAT)
        s1.push(HEARTBEAT)
        await until(lambda: h.stream.stats.duplicate_frames == 2)
        assert h.stamps() == [T1]
        assert [t["id"] for t in h.trades()] == ["x1"]
        assert h.stream.stats.heartbeats == 2
    finally:
        await h.stop()


async def test_a_late_copy_of_an_older_book_never_replaces_a_newer_one(venue):
    h = Harness(connections=2, rotate_after_s=3600)
    await h.start(venue, 2)
    s0, s1 = venue.sockets[:2]
    try:
        s0.push(book("a", T1, bid="0.40"))
        await until(lambda: h.stamps() == [T1])
        s1.push(book("a", T2, bid="0.41"))           # the other socket is ahead
        await until(lambda: h.stamps() == [T1, T2])
        s0.push(book("a", T2, bid="0.41"))           # socket 0 catches up: a copy
        s1.push(book("a", T1, bid="0.40"))           # and an old copy arrives late
        await until(lambda: h.stream.stats.stale_frames == 1
                    and h.stream.stats.duplicate_frames == 1)
        assert h.stamps() == [T1, T2]
        assert h.frames[-1]["marketData"]["bids"][0]["px"]["value"] == "0.41"
    finally:
        await h.stop()


async def test_a_socket_closed_with_1001_is_covered_by_the_other(venue):
    h = Harness(connections=2, rotate_after_s=3600, max_backoff_s=0.5)
    await h.start(venue, 2)
    s0, s1 = venue.sockets[:2]
    try:
        await h.stream.add(MARKET_DATA, ["a"])
        s0.push(book("a", T1))
        await until(lambda: T1 in h.stamps())
        s0.close(1001, "max connection age")
        s1.push(book("a", T3))                       # arrives while socket 0 is down
        await until(lambda: T3 in h.stamps())
        assert h.stream.stats.down_s == 0.0          # the other socket never went quiet
        await until(lambda: len(venue.sockets) == 3)  # the dropped slot reconnects
        new = venue.sockets[2]
        await until(lambda: len(new.subscribed()) == 1)
        new.push(book("a", T3))                      # its snapshot repeats what we have
        new.push(book("a", T4))
        s1.push(book("a", T4))
        await until(lambda: h.stream.stats.duplicate_frames >= 2)
        assert h.stamps() == [T1, T3, T4]
        dropped = [e for e in h.events if e["event"] == "disconnected"]
        assert len(dropped) == 1 and "1001" in dropped[0]["reason"]
        assert dropped[0]["live"] == 1
        assert h.stream.stats.down_s == 0.0 and h.stream.stats.disconnects == 1
    finally:
        await h.stop()


async def test_a_repeat_from_one_socket_is_delivered_repeated(venue):
    h = Harness(connections=2, rotate_after_s=3600)
    await h.start(venue, 2)
    s0, s1 = venue.sockets[:2]
    try:
        s0.push(book("a", T1))
        s0.push(book("a", T1))
        s1.push(book("a", T1))
        s1.push(book("a", T1))
        await until(lambda: h.stream.stats.duplicate_frames == 2)
        assert h.stamps() == [T1, T1]
    finally:
        await h.stop()


async def test_planned_rotation_replaces_each_socket_without_a_gap(venue):
    h = Harness(connections=2, rotate_after_s=1.0)
    await h.start(venue, 2)
    try:
        await until(lambda: h.stream.stats.rotations >= 3, timeout=6.0)
        assert h.stream.stats.down_s == 0.0          # one socket always carried the feed
        planned = [e for e in h.events if e["event"] == "disconnected" and e["planned"]]
        assert len(planned) >= 3 and all("planned rotation" in e["reason"] for e in planned)
        assert len(venue.sockets) >= 4               # 2 opens, then one per rotation
    finally:
        await h.stop()


async def test_a_single_connection_keeps_the_old_behaviour(venue):
    h = Harness(connections=1)
    await h.start(venue, 1)
    s0 = venue.sockets[0]
    try:
        s0.push(book("a", T1))
        s0.push(book("a", T1))                       # not merged: one socket, two frames
        await until(lambda: len(h.stamps()) == 2)
        assert len(venue.sockets) == 1
        assert h.stream.stats.duplicate_frames == 0 and h.stream.stats.live == 1
        assert h.stream._deadline == {}
    finally:
        await h.stop()


# ---- private feed: pongs count as liveness (M18) ------------------------------------------

async def test_private_feed_stays_up_on_pongs_while_the_venue_sends_nothing():
    from websockets.asyncio.server import serve

    from venues.pm_us.ws import PrivateFeed

    async def handler(ws):
        for _ in range(3):                       # the three subscriptions, then silence
            await ws.recv()
        await ws.wait_closed()

    events: list[dict] = []
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        feed = PrivateFeed(f"ws://127.0.0.1:{port}", SIGNER, lambda t, raw: None,
                           lambda t, ev: events.append(ev), stall_s=0.5, ping_s=0.1)
        task = asyncio.create_task(feed.run())
        await until(lambda: feed.pongs >= 8, timeout=4.0)   # 0.8 s of silence: over the stall
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert feed.connects == 1 and feed.disconnects == 0 and feed.frames == 0
    assert [e["event"] for e in events] == ["connected"]


async def test_private_feed_still_replaces_a_socket_that_answers_nothing():
    from websockets.asyncio.server import serve

    from venues.pm_us.ws import PrivateFeed

    async def handler(ws):
        for _ in range(3):
            await ws.recv()
        await ws.wait_closed()

    events: list[dict] = []
    async with serve(handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        # Pings come every 30 s, longer than the stall, so no pong can arrive in time.
        feed = PrivateFeed(f"ws://127.0.0.1:{port}", SIGNER, lambda t, raw: None,
                           lambda t, ev: events.append(ev), stall_s=0.3, ping_s=30.0,
                           max_backoff_s=0.2)
        task = asyncio.create_task(feed.run())
        await until(lambda: feed.disconnects >= 2, timeout=6.0)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    dropped = [e for e in events if e["event"] == "disconnected"]
    assert feed.pongs == 0 and feed.connects >= 2
    assert all("no frame or pong for 0.3 s" in e["reason"] for e in dropped[:2])
