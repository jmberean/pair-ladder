"""Venue books from the markets WebSocket, with staleness rules (plan 7.1).

A book is unusable when its market's state is not open (Dec 6, 2026: BTC 5m and 15m went
HALTED without notice), when no frame came within `max_age`, or when a trade print arrived
and no book frame followed it within `print_gap` (Dec 6, 2026: book frames stopped for hours on
every market while prints continued, and the REST book froze with them).
"""

from __future__ import annotations

import asyncio
import contextlib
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


class VenueBooks:
    def __init__(self, depth: int = 5) -> None:
        self.depth = depth
        self.books: dict[str, Book] = {}
        self.last_trade: dict[str, float] = {}
        self.state: dict[str, str] = {}
        self.frames = 0

    def on_frame(self, recv_ms: int, msg: dict) -> None:
        t = recv_ms / 1000
        if "marketData" in msg:
            md = msg["marketData"]
            if md.get("state"):
                self.state[md["marketSlug"]] = md["state"]
            self.books[md["marketSlug"]] = Book(_levels(md.get("bids"), True, self.depth),
                                                _levels(md.get("offers"), False, self.depth), t)
            self.frames += 1
        elif "trade" in msg:
            self.last_trade[msg["trade"]["marketSlug"]] = t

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
