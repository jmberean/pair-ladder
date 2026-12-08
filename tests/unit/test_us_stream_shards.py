"""Subscriptions spread over connections so that none holds more than the venue's cap.

The fake venue counts open requests per connection and refuses one past its cap with the
venue's text (seen in the raw log on 2026-12-08), so these tests exercise the recorder's
real MarketStream code over a socket.
"""

import asyncio
import base64
import gzip
import json
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
from websockets.asyncio.server import serve

from recorder.us_stream import (
    CAP_REJECT,
    VENUE_MAX_SUBS_PER_CONNECTION,
    RecordParams,
    UsRecorder,
    choose_shard,
    is_cap_reject,
)
from venues.pm_us.auth import Signer
from venues.pm_us.client import UsClient, UsSettings
from venues.pm_us.ws import TRADE

SIGNER = Signer.from_secret("kid", base64.b64encode(bytes(range(32))).decode())
SETTINGS = UsSettings("https://api.test", "https://gw.test", "unused", 1000.0, 4, 5.0, 0,
                      "test")


def _market(slug: str, start: float, end: float, horizon: str = "5m") -> dict:
    iso = lambda t: datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")  # noqa: E731
    return {"slug": slug, "status": "MARKET_STATUS_OPEN", "closed": False,
            "orderPriceMinTickSize": 0.01, "minimumTradeQty": 0.01, "feeCoefficient": 0.11,
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                                "asset": {"symbol": "btc"}, "horizon": horizon,
                                "windowStart": iso(start), "windowEnd": iso(end)}}


def _params(root: Path, **over) -> RecordParams:
    base = dict(
        data_root=str(root), assets=("btc",), horizons=("5m",),
        # no book requests in these tests: each window is one trade request
        book_lead_s=-1e9, lookahead_s=0,
        slug_template="cpc-{asset}-updown-{horizon}-{t:%Y-%m-%d-%H%M}z",
        levels=5, refresh_s=0.2, raw_flush_s=0.2, flush_s=0.5, settle_delay_s=60,
        settle_retry_s=120, settle_per_refresh=20, retire_grace_s=120, stall_s=5,
        max_backoff_s=0.2, rescan_days=2, clock_check_s=3600, clock_server="127.0.0.1")
    base.update(over)
    return RecordParams(**base)


class CapVenue:
    """Markets socket with the venue's per-connection cap: it counts open requests on each
    connection, refuses one past `cap`, and frees a slot on an unsubscribe."""

    def __init__(self, cap: int) -> None:
        self.cap = cap
        self.conns: list[dict] = []

    async def handler(self, ws) -> None:
        conn = {"ws": ws, "alive": True, "open": {}, "max_open": 0, "sent": [],
                "refused": [], "unsubscribed": []}
        self.conns.append(conn)

        async def beat() -> None:
            try:
                while True:
                    await ws.send(json.dumps({"heartbeat": {}}))
                    await asyncio.sleep(0.2)
            except Exception:  # the socket closed
                return

        hb = asyncio.create_task(beat())
        try:
            async for raw in ws:
                msg = json.loads(raw)
                if "unsubscribe" in msg:
                    rid = msg["unsubscribe"]["requestId"]
                    conn["unsubscribed"].append(rid)
                    conn["open"].pop(rid, None)
                    continue
                sub = msg.get("subscribe")
                if not sub:
                    continue
                rid, slugs = sub["requestId"], tuple(sub["marketSlugs"])
                conn["sent"].append((rid, slugs))
                if len(conn["open"]) >= self.cap:
                    conn["refused"].append(rid)
                    await ws.send(json.dumps({"requestId": rid, "error": CAP_REJECT,
                                              "subscriptionType": sub["subscriptionType"]}))
                    continue
                conn["open"][rid] = slugs
                conn["max_open"] = max(conn["max_open"], len(conn["open"]))
        finally:
            conn["alive"] = False
            hb.cancel()

    def accepted(self) -> set[str]:
        """Slugs with an open request on a live connection."""
        return {s for c in self.conns if c["alive"] for slugs in c["open"].values()
                for s in slugs}


async def _until(rec: UsRecorder, pred, timeout: float = 5.0) -> None:
    """Wait for pred while the recorder ticks (refused requests are moved by tick)."""
    deadline = time.monotonic() + timeout
    while True:
        await rec.tick()
        if pred():
            return
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.02)


def _events(rec: UsRecorder, root: Path) -> list[dict]:
    rec.flush_raw()
    out = []
    for f in sorted((root / "us" / "raw_ws").rglob("*.jsonl.gz")):
        with gzip.open(f, "rt") as fh:
            out += [json.loads(line)["event"] for line in fh if '"event"' in line]
    return out


def _listing_handler(listing: list[dict]):
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/v1/markets":
            return httpx.Response(200, json={"markets": listing})
        return httpx.Response(404, json={})
    return handler


# ---- placement policy (pure) ---------------------------------------------------------------


def test_choose_shard_fills_btc5m_first_and_opens_connections_before_touching_zero():
    cap, max_shards = 2, 3
    assert choose_shard([], cap, max_shards, priority=False) == 0
    assert choose_shard([1, 0, 0], cap, max_shards, priority=True) == 0
    assert choose_shard([2, 1], cap, max_shards, priority=True) == 1
    assert choose_shard([2], cap, max_shards, priority=True) == 1
    # other products never take connection 0 while another connection can be opened
    assert choose_shard([1], cap, max_shards, priority=False) == 1
    assert choose_shard([2], cap, max_shards, priority=False) == 1
    assert choose_shard([1, 0], cap, max_shards, priority=False) == 1
    # at the connection limit, other products use connection 0 if it has room, then wait
    assert choose_shard([1, 2, 2], cap, max_shards, priority=False) == 0
    assert choose_shard([2, 2, 2], cap, max_shards, priority=False) is None
    assert choose_shard([2, 2, 2], cap, max_shards, priority=True) is None
    # a single connection is all there is
    assert choose_shard([1], cap, 1, priority=False) == 0
    assert choose_shard([2], cap, 1, priority=False) is None


def test_the_default_cap_is_the_observed_venue_cap():
    assert VENUE_MAX_SUBS_PER_CONNECTION == 10
    assert RecordParams.__dataclass_fields__["max_subs_per_connection"].default == 10


def test_is_cap_reject_matches_the_venue_text_only():
    assert is_cap_reject({"requestId": "pl-t-22", "error": CAP_REJECT,
                          "subscriptionType": "SUBSCRIPTION_TYPE_TRADE"})
    assert not is_cap_reject({"request_id": "zz", "error": "unknown"})
    assert not is_cap_reject({"marketData": {}})


# ---- recorder over a capped venue -------------------------------------------------------


async def test_no_connection_is_asked_for_more_than_the_cap(tmp_path):
    now = time.time()
    listing: list[dict] = []
    venue = CapVenue(cap=2)
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            rec = UsRecorder(c, SIGNER, _params(tmp_path, max_subs_per_connection=2),
                             f"ws://127.0.0.1:{port}")
            try:
                for k in range(5):  # five windows, one trade request each
                    listing.append(_market(f"w{k}", now - 10, now + 1000))
                    await rec.refresh(now)
                    await rec.tick(now)
                await _until(rec, lambda: venue.accepted() == {f"w{k}" for k in range(5)})
                assert rec.stats.subscribe_rejected == 0
                assert all(not conn["refused"] for conn in venue.conns)
                assert all(conn["max_open"] <= 2 for conn in venue.conns)
                assert len(rec.shards) == 3          # 5 requests, 2 per connection
                assert rec.stats.connections_peak == 3
            finally:
                await rec._stop_tasks()


async def test_a_refused_request_is_logged_with_its_slugs_and_placed_elsewhere(tmp_path):
    now = time.time()
    listing: list[dict] = []
    venue = CapVenue(cap=2)                       # the venue allows two per connection
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            # the recorder believes three fit, so the third request is refused
            rec = UsRecorder(c, SIGNER, _params(tmp_path, max_subs_per_connection=3),
                             f"ws://127.0.0.1:{port}")
            try:
                for k in range(3):
                    listing.append(_market(f"w{k}", now - 10, now + 1000))
                    await rec.refresh(now)
                    await rec.tick(now)
                await _until(rec, lambda: venue.accepted() == {"w0", "w1", "w2"})
                assert rec.stats.subscribe_rejected == 1
                assert rec.stats.subscribe_retried == 1
                assert rec.stats.subscribe_failed == 0
                assert len(venue.conns[0]["refused"]) == 1

                rej = [e for e in _events(rec, tmp_path)
                       if e.get("event") == "subscribe_rejected"]
                assert len(rej) == 1
                assert rej[0]["slugs"] == ["w2"] and rej[0]["kind"] == TRADE
                assert rej[0]["shard"] == 0 and rej[0]["error"] == CAP_REJECT

                # A reconnect of connection 0 resends only what it still holds (w0 and w1):
                # the refused request is not sent back to it, so nothing is refused again.
                await venue.conns[0]["ws"].close()
                await _until(rec, lambda: len(venue.conns) >= 3 and venue.accepted()
                             == {"w0", "w1", "w2"})
                resent = venue.conns[2]["sent"]
                assert sorted(s for _, slugs in resent for s in slugs) == ["w0", "w1"]
                assert venue.conns[2]["refused"] == []
                assert rec.stats.subscribe_rejected == 1
            finally:
                await rec._stop_tasks()


async def test_requests_are_unsubscribed_after_their_windows_end(tmp_path):
    now = time.time()
    listing = [_market("old", now - 10, now + 2)]
    venue = CapVenue(cap=1)                       # one request per connection
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            rec = UsRecorder(c, SIGNER,
                             _params(tmp_path, max_subs_per_connection=1,
                                     max_connections=2, retire_grace_s=1.0),
                             f"ws://127.0.0.1:{port}")
            try:
                await rec.refresh(now)
                await rec.tick(now)
                listing.append(_market("new", now - 10, now + 1000))
                await rec.refresh(now)
                await rec.tick(now)
                await _until(rec, lambda: venue.accepted() == {"old", "new"})
                assert len(rec.shards) == 2

                # "old" ended at now+2; its grace (1 s) is over at now+3.5
                await rec.refresh(now + 3.5)
                await rec.tick(now + 3.5)
                old_conn = next(c for c in venue.conns
                                if any("old" in slugs for _, slugs in c["sent"]))
                await _until(rec, lambda: old_conn["unsubscribed"] != [])
                await _until(rec, lambda: venue.accepted() == {"new"})
                assert rec.stats.unsubscribed == 1
                assert rec.stats.subscribe_rejected == 0
                assert 0 not in rec._tasks        # the emptied connection is stopped
                assert 1 in rec._tasks            # the connection holding "new" still runs
                unsub = [e for e in _events(rec, tmp_path) if e.get("event") == "unsubscribe"]
                assert [e["request_id"] for e in unsub] == old_conn["unsubscribed"]
            finally:
                await rec._stop_tasks()


async def test_a_request_with_no_room_waits_and_is_placed_when_a_slot_frees(tmp_path):
    now = time.time()
    listing = [_market("a", now - 10, now + 3)]
    venue = CapVenue(cap=1)
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            rec = UsRecorder(c, SIGNER,
                             _params(tmp_path, max_subs_per_connection=1, max_connections=1,
                                     retire_grace_s=0.5),
                             f"ws://127.0.0.1:{port}")
            try:
                await rec.refresh(now)
                await rec.tick(now)
                await _until(rec, lambda: venue.accepted() == {"a"})

                listing.append(_market("b", now - 10, now + 1000))
                await rec.refresh(now)
                await rec.tick(now)
                assert [w.slugs for w in rec.waiting] == [("b",)]
                assert rec.stats.subscribe_waiting_peak == 1
                assert any(e.get("event") == "subscribe_waiting"
                           and e["slugs"] == ["b"] for e in _events(rec, tmp_path))

                # "a" ends at now+3 and is unsubscribed; "b" takes its slot
                await rec.refresh(now + 4)
                await rec.tick(now + 4)
                await _until(rec, lambda: venue.accepted() == {"b"})
                assert rec.waiting == []
                assert rec.stats.subscribe_dropped == 0
            finally:
                await rec._stop_tasks()


async def test_run_keeps_every_connection_under_the_cap_as_windows_arrive(tmp_path):
    now = time.time()
    listing: list[dict] = []
    venue = CapVenue(cap=2)
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            rec = UsRecorder(c, SIGNER, _params(tmp_path, max_subs_per_connection=2),
                             f"ws://127.0.0.1:{port}")

            async def arrive() -> None:
                for k in range(5):
                    listing.append(_market(f"w{k}", now - 10, now + 1000))
                    await asyncio.sleep(0.3)

            feeder = asyncio.create_task(arrive())
            summary = await rec.run(duration_s=4.0)
            await feeder
    sent = {slug for conn in venue.conns for _, slugs in conn["sent"] for slug in slugs}
    assert sent == {f"w{k}" for k in range(5)}
    assert all(conn["max_open"] <= 2 and not conn["refused"] for conn in venue.conns)
    assert summary["subscribe_rejected"] == 0 and summary["waiting_now"] == 0
    assert summary["connections_peak"] >= 3
    assert len(summary["shards"]) >= 3


async def test_btc5m_is_its_own_request_on_connection_zero(tmp_path):
    now = time.time()
    listing = [_market("w0", now - 10, now + 1000),
               _market("v0", now - 10, now + 1000, horizon="15m")]
    venue = CapVenue(cap=10)
    async with serve(venue.handler, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with UsClient(SETTINGS, transport=httpx.MockTransport(
                _listing_handler(listing))) as c:
            rec = UsRecorder(c, SIGNER, _params(tmp_path, horizons=("5m", "15m")),
                             f"ws://127.0.0.1:{port}")
            try:
                await rec.refresh(now)   # both windows in one refresh
                await rec.tick(now)
                await _until(rec, lambda: venue.accepted() == {"w0", "v0"})
                assert {idx: sub.slugs for (idx, _), sub in rec.subs.items()} == {
                    0: ("w0",), 1: ("v0",)}
            finally:
                await rec._stop_tasks()
