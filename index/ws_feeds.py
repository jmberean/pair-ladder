"""Streaming order books from the BRTI constituent exchanges' public WebSockets.

Each exchange has a pure handler `handle(book, msg)` that mutates a LiveBook and raises
`Resync` when the stream can no longer be trusted (sequence gap, bad checksum). The
connection loop then reconnects and rebuilds the book from a fresh snapshot.

Methodology note (section 3, "Retrieval Time"): for a real-time feed the retrieval
time is "the most recent time as of which the Calculation Agent has a valid Order Book
from an unbroken connection". A synced, connected book is therefore valid *now*; we
also keep `as_of`, the receive time of the last message, for diagnostics.
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import time
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field

import websockets

from index.brti import ExchangeBook, clean_book

log = logging.getLogger(__name__)


class Resync(Exception):
    """The local book can't be trusted; reconnect and rebuild from a snapshot."""


@dataclass
class LiveBook:
    exchange: str
    bids: dict[float, float] = field(default_factory=dict)
    asks: dict[float, float] = field(default_factory=dict)
    synced: bool = False
    connected: bool = False
    as_of: float = 0.0  # receive time of the last applied message
    seq: int | None = None  # last sequence number, where the venue provides one
    updates: int = 0
    resyncs: int = 0
    # Optional REST supplement for feeds whose stream is shallower than the index needs:
    # only levels beyond the stream's worst price on each side are used.
    deep_bids: list[tuple[float, float]] = field(default_factory=list)
    deep_asks: list[tuple[float, float]] = field(default_factory=list)
    deep_as_of: float = 0.0
    # When depth last changed (set/replace), not when any message arrived: a socket that stays
    # up but stops sending book updates must age out of the index (Codex audit #21, Dec 9).
    depth_t: float = 0.0

    def reset(self) -> None:
        self.bids.clear()
        self.asks.clear()
        self.synced = False
        self.seq = None
        self.depth_t = 0.0

    def set(self, side: dict[float, float], price: float, qty: float) -> None:
        self.depth_t = time.time()
        if qty <= 0:
            side.pop(price, None)
        else:
            side[price] = qty

    def replace(self, bids, asks) -> None:
        self.bids = {float(p): float(q) for p, q in bids if float(q) > 0}
        self.asks = {float(p): float(q) for p, q in asks if float(q) > 0}
        self.synced = True
        self.depth_t = time.time()

    def snapshot(self, t: float, keep_within: float) -> ExchangeBook | None:
        """Sorted, screened, trimmed book valid at time t, or None if not usable."""
        if not (self.synced and self.connected and self.bids and self.asks):
            return None
        bb, ba = max(self.bids), min(self.asks)
        bids = [(p, q) for p, q in self.bids.items() if p >= bb * (1 - keep_within)]
        asks = [(p, q) for p, q in self.asks.items() if p <= ba * (1 + keep_within)]
        if self.deep_bids or self.deep_asks:
            wb, wa = min(self.bids), max(self.asks)  # stream's worst prices
            bids += [(p, q) for p, q in self.deep_bids if bb * (1 - keep_within) <= p < wb]
            asks += [(p, q) for p, q in self.deep_asks if wa < p <= ba * (1 + keep_within)]
        # Retrieval time is when depth last changed (5.1 ages it), never later than t.
        return clean_book(self.exchange, min(t, self.depth_t) if self.depth_t else t, bids, asks)


Handler = Callable[[LiveBook, dict], None]


# ---- handlers (pure: book + parsed message) ---------------------------------------------


def coinbase(book: LiveBook, m: dict) -> None:
    """Advanced Trade `level2`. sequence_num is per connection and must be contiguous."""
    seq = m.get("sequence_num")
    if seq is not None:
        if book.seq is not None and seq != book.seq + 1:
            raise Resync(f"coinbase sequence gap {book.seq} -> {seq}")
        book.seq = seq
    if m.get("channel") != "l2_data":
        return
    for ev in m.get("events", []):
        if ev.get("product_id") != "BTC-USD":
            continue
        if ev["type"] == "snapshot":
            book.bids.clear()
            book.asks.clear()
            book.synced = True
        elif not book.synced:
            raise Resync("coinbase update before snapshot")
        for u in ev.get("updates", []):
            side = book.bids if u["side"] == "bid" else book.asks
            book.set(side, float(u["price_level"]), float(u["new_quantity"]))


KRAKEN_DEPTH = 1000
KRAKEN_PRICE_DP, KRAKEN_QTY_DP = 1, 8  # BTC/USD precision used in the v2 book checksum


def kraken_checksum(book: LiveBook) -> int:
    """CRC32 over the top 10 asks (ascending) then bids (descending): each price and
    qty formatted to the pair's precision, '.' removed, leading zeros stripped."""

    def fmt(x: float, dp: int) -> str:
        return f"{x:.{dp}f}".replace(".", "").lstrip("0")

    s = "".join(fmt(p, KRAKEN_PRICE_DP) + fmt(book.asks[p], KRAKEN_QTY_DP)
                for p in sorted(book.asks)[:10])
    s += "".join(fmt(p, KRAKEN_PRICE_DP) + fmt(book.bids[p], KRAKEN_QTY_DP)
                 for p in sorted(book.bids, reverse=True)[:10])
    return zlib.crc32(s.encode())


def _kraken_truncate(book: LiveBook) -> None:
    for side, rev in ((book.bids, True), (book.asks, False)):
        if len(side) > KRAKEN_DEPTH:
            for p in sorted(side, reverse=rev)[KRAKEN_DEPTH:]:
                del side[p]


def kraken(book: LiveBook, m: dict) -> None:
    """v2 `book`, depth 1000. Levels pushed out of the subscribed depth must be dropped
    locally; the checksum on every message verifies the top 10."""
    if m.get("channel") != "book":
        return
    for d in m.get("data", []):
        if d.get("symbol") != "BTC/USD":
            continue
        if m.get("type") == "snapshot":
            book.replace([(x["price"], x["qty"]) for x in d["bids"]],
                         [(x["price"], x["qty"]) for x in d["asks"]])
        else:
            if not book.synced:
                raise Resync("kraken update before snapshot")
            for x in d.get("bids", []):
                book.set(book.bids, float(x["price"]), float(x["qty"]))
            for x in d.get("asks", []):
                book.set(book.asks, float(x["price"]), float(x["qty"]))
        _kraken_truncate(book)
        cs = d.get("checksum")
        if cs is not None and kraken_checksum(book) != int(cs):
            raise Resync("kraken checksum mismatch")


def bitstamp(book: LiveBook, m: dict) -> None:
    """`order_book_btcusd`: every message is the full top-100 book."""
    if m.get("event") != "data":
        return
    d = m["data"]
    book.replace(d["bids"], d["asks"])


def gemini(book: LiveBook, m: dict) -> None:
    """v2 `l2`: the first l2_updates message carries the whole book; later ones carry
    changes [side, price, qty] with qty 0 removing a level. No sequence numbers."""
    if m.get("type") != "l2_updates" or m.get("symbol") != "BTCUSD":
        return
    if not book.synced:
        book.bids.clear()
        book.asks.clear()
        book.synced = True
    for side, price, qty in m.get("changes", []):
        book.set(book.bids if side == "buy" else book.asks, float(price), float(qty))


def cryptocom(book: LiveBook, m: dict) -> None:
    """`book.BTC_USD.<depth>` with SNAPSHOT_AND_UPDATE: each update carries u and pu,
    and pu must equal the previous u."""
    if m.get("method") == "public/heartbeat":
        return
    if m.get("code") not in (None, 0):
        raise Resync(f"crypto.com error {m.get('code')}: {m.get('message')}")
    r = m.get("result") or {}
    ch = r.get("channel")
    for d in r.get("data", []):
        if ch == "book":
            book.replace([x[:2] for x in d["bids"]], [x[:2] for x in d["asks"]])
            book.seq = d.get("u")
        elif ch == "book.update":
            if not book.synced:
                raise Resync("crypto.com update before snapshot")
            pu, u = d.get("pu"), d.get("u")
            if book.seq is not None and pu is not None and pu != book.seq:
                raise Resync(f"crypto.com sequence gap pu {pu} != {book.seq}")
            up = d.get("update", {})
            for p, q, *_ in up.get("bids", []):
                book.set(book.bids, float(p), float(q))
            for p, q, *_ in up.get("asks", []):
                book.set(book.asks, float(p), float(q))
            book.seq = u


def bullish(book: LiveBook, m: dict) -> None:
    """`l2Orderbook` (V1TALevel2): snapshots with flat [price, qty, price, qty, ...]."""
    if m.get("type") != "snapshot" or m.get("dataType") != "V1TALevel2":
        return
    d = m["data"]

    def pairs(flat):
        return list(zip(flat[0::2], flat[1::2], strict=True))

    book.replace(pairs(d["bids"]), pairs(d["asks"]))


def lmax(book: LiveBook, m: dict) -> None:
    """`ORDER_BOOK`: a full snapshot about once a second."""
    if m.get("type") != "ORDER_BOOK" or m.get("instrument_id") != "btc-usd":
        return
    if m.get("status") != "OPEN":
        book.synced = False
        return
    book.replace([(x["price"], x["quantity"]) for x in m["bids"]],
                 [(x["price"], x["quantity"]) for x in m["asks"]])


@dataclass(frozen=True)
class FeedSpec:
    name: str
    url: str
    subscribe: list[dict]
    handler: Handler
    ping_interval: float | None = 20.0  # None: rely on the receive timeout instead


def specs(cryptocom_depth: int = 50) -> list[FeedSpec]:
    """Crypto.com's WebSocket accepts depth 10 or 50 (150 is rejected as an
    "Unsupported depth/interval combination")."""
    return [
        FeedSpec("coinbase", "wss://advanced-trade-ws.coinbase.com",
                 [{"type": "subscribe", "product_ids": ["BTC-USD"], "channel": "level2"},
                  {"type": "subscribe", "product_ids": ["BTC-USD"], "channel": "heartbeats"}],
                 coinbase),
        FeedSpec("kraken", "wss://ws.kraken.com/v2",
                 [{"method": "subscribe", "params": {"channel": "book", "symbol": ["BTC/USD"],
                                                     "depth": KRAKEN_DEPTH}}], kraken),
        FeedSpec("bitstamp", "wss://ws.bitstamp.net",
                 [{"event": "bts:subscribe", "data": {"channel": "order_book_btcusd"}}],
                 bitstamp),
        FeedSpec("gemini", "wss://api.gemini.com/v2/marketdata",
                 [{"type": "subscribe", "subscriptions": [{"name": "l2",
                                                           "symbols": ["BTCUSD"]}]}], gemini),
        FeedSpec("cryptocom", "wss://stream.crypto.com/exchange/v1/market",
                 [{"id": 1, "method": "subscribe",
                   "params": {"channels": [f"book.BTC_USD.{cryptocom_depth}"],
                              "book_subscription_type": "SNAPSHOT_AND_UPDATE",
                              "book_update_frequency": 10}}], cryptocom),
        FeedSpec("bullish", "wss://api.exchange.bullish.com/trading-api/v1/market-data/orderbook",
                 [{"jsonrpc": "2.0", "type": "command", "method": "subscribe",
                   "params": {"topic": "l2Orderbook", "symbol": "BTCUSD"}, "id": "1"}],
                 bullish),
        FeedSpec("lmax", "wss://public-data-api.london-digital.lmax.com/v1/web-socket",
                 [{"type": "SUBSCRIBE", "channels": [{"name": "ORDER_BOOK",
                                                       "instruments": ["btc-usd"]}]}], lmax,
                 ping_interval=None),  # LMAX closes with 1008 "Excessive pings received"
    ]


async def run_feed(spec: FeedSpec, book: LiveBook, user_agent: str,
                   stop: asyncio.Event) -> None:
    """Connect, subscribe, apply messages; reconnect with jittered backoff on any error.

    Crypto.com requires a heartbeat reply; it's answered here.
    """
    backoff = 1.0
    while not stop.is_set():
        try:
            async with websockets.connect(spec.url, open_timeout=10,
                                          ping_interval=spec.ping_interval,
                                          max_size=2**24,
                                          user_agent_header=user_agent) as ws:
                book.reset()
                book.connected = True
                for msg in spec.subscribe:
                    await ws.send(json.dumps(msg))
                backoff = 1.0
                while not stop.is_set():
                    raw = await asyncio.wait_for(ws.recv(), timeout=30)
                    m = json.loads(raw)
                    if m.get("method") == "public/heartbeat":
                        await ws.send(json.dumps({"id": m.get("id"),
                                                  "method": "public/respond-heartbeat"}))
                        continue
                    spec.handler(book, m)
                    book.as_of = time.time()
                    book.updates += 1
        except Resync as e:
            book.resyncs += 1
            log.warning("%s resync: %s", spec.name, e)
        except Exception as e:  # network, protocol, parse: reconnect
            log.warning("%s disconnected: %s: %s", spec.name, type(e).__name__, e)
        finally:
            book.connected = False
            book.synced = False
        if not stop.is_set():
            await asyncio.sleep(backoff * random.uniform(0.5, 1.5))
            backoff = min(backoff * 2, 30.0)


async def run_deep_supplement(book: LiveBook, url: str, parse, interval_s: float,
                              user_agent: str, stop: asyncio.Event,
                              max_age_s: float = 10.0) -> None:
    """Poll a REST book and keep it as the deep supplement; drop it once stale."""
    import httpx

    async with httpx.AsyncClient(timeout=5.0, headers={"User-Agent": user_agent}) as http:
        while not stop.is_set():
            t0 = time.time()
            try:
                r = await http.get(url)
                r.raise_for_status()
                bids, asks = parse(r.json())
                book.deep_bids, book.deep_asks = bids, asks
                book.deep_as_of = t0
            except Exception as e:
                log.debug("%s deep supplement failed: %s", book.exchange, e)
            if book.deep_as_of and time.time() - book.deep_as_of > max_age_s:
                book.deep_bids, book.deep_asks = [], []
            await asyncio.sleep(max(0.0, interval_s - (time.time() - t0)))


def snapshot_all(books: dict[str, LiveBook], t: float, keep_within: float
                 ) -> dict[str, ExchangeBook | None]:
    return {n: b.snapshot(t, keep_within) for n, b in books.items()}


def book_depth_reach(b: ExchangeBook) -> tuple[float, float]:
    """How far the book reaches from mid, in fractions (bid side, ask side)."""
    mid = b.mid
    return float(1 - b.bids[-1, 0] / mid), float(b.asks[-1, 0] / mid - 1)

