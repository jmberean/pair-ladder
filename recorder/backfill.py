"""Backfill resolved windows of an international product into Parquet.

For each window: Gamma market record, all taker fills (default /v2/trades), and all
fill records (taker_only=false). Maker records are derived later as all minus taker.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from config.loader import Product
from recorder.store import Store
from venues.pm_intl_ro.client import IntlReadOnlyClient
from venues.pm_intl_ro.parse import parse_market, trade_rows

log = logging.getLogger(__name__)

# A window is only fetched once it has been closed this long, so late fills and
# resolution have landed.
SETTLE_GRACE_S = 15 * 60


@dataclass
class BackfillReport:
    expected: int = 0
    already_present: int = 0
    written: int = 0
    missing_event: list[int] = field(default_factory=list)
    unresolved: list[int] = field(default_factory=list)
    failed: dict[int, str] = field(default_factory=dict)
    taker_fills: int = 0
    all_fills: int = 0

    def summary(self) -> str:
        return (
            f"windows expected {self.expected}, present {self.already_present}, "
            f"written {self.written}, no event {len(self.missing_event)}, "
            f"unresolved {len(self.unresolved)}, failed {len(self.failed)}; "
            f"fills taker {self.taker_fills:,}, all {self.all_fills:,}"
        )


async def fetch_window(client: IntlReadOnlyClient, store: Store, product: Product,
                       ws: int, rep: BackfillReport) -> None:
    ev = await client.get_event_by_slug(product.slug(ws))
    if ev is None:
        rep.missing_event.append(ws)
        return
    mkt = parse_market(ev, product=product.name, window_start=ws, tenor_s=product.tenor_s,
                       fetched_at=int(time.time()))
    if mkt.up_won is None:
        rep.unresolved.append(ws)
        return
    taker, all_ = await asyncio.gather(
        client.get_trades(mkt.condition_id, taker_only=True),
        client.get_trades(mkt.condition_id, taker_only=False),
    )
    taker_rows = trade_rows(taker, window_start=ws, condition_id=mkt.condition_id)
    all_rows = trade_rows(all_, window_start=ws, condition_id=mkt.condition_id)
    if len(all_rows) < len(taker_rows):
        raise RuntimeError(f"all fills {len(all_rows)} < taker fills {len(taker_rows)}")
    store.write_window(ws, mkt.row(), taker_rows, all_rows)
    rep.written += 1
    rep.taker_fills += len(taker_rows)
    rep.all_fills += len(all_rows)


async def backfill(client: IntlReadOnlyClient, store: Store, product: Product,
                   start_ts: int, end_ts: int, *, refetch: bool = False) -> BackfillReport:
    latest = int(time.time()) - SETTLE_GRACE_S - product.tenor_s
    windows = product.window_starts(start_ts, min(end_ts, latest + 1))
    rep = BackfillReport(expected=len(windows))
    todo = []
    for ws in windows:
        if not refetch and store.has_window(ws):
            rep.already_present += 1
        else:
            todo.append(ws)

    done = 0

    async def one(ws: int) -> None:
        nonlocal done
        try:
            await fetch_window(client, store, product, ws, rep)
        except Exception as e:  # recorded and reported; one bad window must not stop the run
            rep.failed[ws] = f"{type(e).__name__}: {e}"
            log.warning("window %s failed: %s", ws, e)
        done += 1
        if done % 25 == 0 or done == len(todo):
            log.info("%d/%d windows (%d requests)", done, len(todo), client.requests_made)

    # The client's semaphore and rate limiter bound the real concurrency.
    batch = 64
    for i in range(0, len(todo), batch):
        await asyncio.gather(*(one(ws) for ws in todo[i : i + batch]))
    return rep
