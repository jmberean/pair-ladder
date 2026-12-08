"""Venue books from the markets WebSocket, with staleness rules (plan 7.1).

A book is unusable when its market's state is not open (Dec 6, 2026: BTC 5m and 15m went
HALTED without notice), when no frame came within `max_age`, or when a trade print arrived
and no book frame followed it within `print_gap` (Dec 6, 2026: book frames stopped for hours on
every market while prints continued, and the REST book froze with them).
"""

from __future__ import annotations

import asyncio
import contextlib
from bisect import bisect_right
from collections import deque
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass

from venues.pm_us.auth import Signer
from venues.pm_us.ws import MARKET_DATA, TRADE, MarketStream


@dataclass(frozen=True)
class Book:
    bids: tuple[tuple[float, float], ...]   # (price, qty), best first
    asks: tuple[tuple[float, float], ...]
    recv: float

    @property
    def bid(self) -> float | None:
        return self.bids[0][0] if self.bids else None

    @property
    def ask(self) -> float | None:
        return self.asks[0][0] if self.asks else None

    @property
    def mid(self) -> float | None:
        return None if self.bid is None or self.ask is None else (self.bid + self.ask) / 2

    def best_excluding(self, side: str, own: dict[float, float]) -> float | None:
        """Best price on `side` after removing our own resting size (no self-pennying)."""
        levels = self.bids if side == "bid" else self.asks
        for px, qty in levels:
            if qty - own.get(round(px, 2), 0.0) > 1e-9:
                return px
        return None


def _levels(raw: list[dict] | None, reverse: bool, depth: int) -> tuple:
    lv = [(float(x["px"]["value"]), float(x.get("qty", 0))) for x in raw or []]
    lv = sorted((x for x in lv if x[1] > 0), key=lambda x: x[0], reverse=reverse)
    return tuple(lv[:depth])


def _time_of(entry: tuple[float, float | None]) -> float:
    return entry[0]


class VenueBooks:
    def __init__(self, depth: int = 5, mid_history: int = 6000) -> None:
        if mid_history < 1:
            raise ValueError("mid_history must be at least 1")
        self.depth = depth
        self.mid_history = mid_history
        self.books: dict[str, Book] = {}
        # slug -> (recv time, mid or None for a one-sided book), in receive-time order
        self.mids: dict[str, deque[tuple[float, float | None]]] = {}
        self.last_trade: dict[str, float] = {}
        self.state: dict[str, str] = {}
        self.frames = 0
        # Set on each book frame when the live app wakes on frames (W4-2, `tick_floor_ms`).
        self.updated: asyncio.Event | None = None

    def on_frame(self, recv_ms: int, msg: dict) -> None:
        t = recv_ms / 1000
        if "marketData" in msg:
            md = msg["marketData"]
            slug = md["marketSlug"]
            if md.get("state"):
                self.state[slug] = md["state"]
            book = Book(_levels(md.get("bids"), True, self.depth),
                        _levels(md.get("offers"), False, self.depth), t)
            self.books[slug] = book
            self._record_mid(slug, t, book.mid)
            self.frames += 1
            if self.updated is not None:
                self.updated.set()
        elif "trade" in msg:
            self.last_trade[msg["trade"]["marketSlug"]] = t

    def _record_mid(self, slug: str, t: float, mid: float | None) -> None:
        """Append in time order (the common case, O(1)). A frame received earlier than the
        last one is inserted where it belongs, so mid_at's bisect stays valid. A full
        history drops its oldest entry, and a frame older than all of them is dropped."""
        hist = self.mids.get(slug)
        if hist is None:
            hist = self.mids[slug] = deque(maxlen=self.mid_history)
        if not hist or t >= hist[-1][0]:
            hist.append((t, mid))
            return
        i = bisect_right(hist, t, key=_time_of)
        if len(hist) == hist.maxlen:
            if i == 0:
                return
            hist.popleft()
            i -= 1
        hist.insert(i, (t, mid))

    def mid_at(self, slug: str, t: float) -> tuple[float, float] | None:
        """Mid of the last frame received at or before `t`, and that frame's receive time.

        Markouts use this (B3): a fill at `t` is marked at mid_at(slug, t + h), so a late
        detection of the fill does not move the horizon. None before the first frame kept
        in the history, and when that frame's book was one-sided (no mid).
        """
        hist = self.mids.get(slug)
        if not hist:
            return None
        i = bisect_right(hist, t, key=_time_of) - 1
        if i < 0:
            return None
        frame_t, mid = hist[i]
        return None if mid is None else (mid, frame_t)

    def get(self, slug: str) -> Book | None:
        return self.books.get(slug)

    def staleness(self, slug: str, now: float, max_age: float, print_gap: float) -> str | None:
        b = self.books.get(slug)
        if b is None:
            return "no venue book"
        st = self.state.get(slug)
        if st is not None and st != "MARKET_STATE_OPEN":
            return f"market {st.removeprefix('MARKET_STATE_').lower()}"
        if now - b.recv > max_age:
            return f"venue book {now - b.recv:.1f} s old"
        lt = self.last_trade.get(slug)
        if lt is not None and lt > b.recv and now - lt > print_gap:
            return "trade print with no book update"
        return None


@contextlib.asynccontextmanager
async def ws_books(ws_base: str, signer: Signer, slugs: list[str], *,
                   on_event: Callable[[int, dict], None] | None = None,
                   wait_s: float = 5.0,
                   connections: int = 2) -> AsyncIterator[tuple[VenueBooks, MarketStream]]:
    """Books and trades for `slugs` from the keyed markets WebSocket, while inside.

    Waits up to `wait_s` for a first book frame of every slug. The REST book is not a
    substitute: on Dec 6, 2026 it served one snapshot for minutes while the stream ran.
    `connections` is passed to MarketStream (2 staggered sockets by default, plan 7.1).
    """
    books = VenueBooks()
    stream = MarketStream(ws_base, signer, books.on_frame, on_event or (lambda t, e: None),
                          connections=connections)
    if slugs:
        await stream.add(MARKET_DATA, slugs)
        await stream.add(TRADE, slugs)
    task = asyncio.create_task(stream.run())
    try:
        for _ in range(int(wait_s / 0.05)):
            if all(books.get(s) for s in slugs):
                break
            await asyncio.sleep(0.05)
        yield books, stream
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
