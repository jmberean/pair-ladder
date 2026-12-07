"""Settled market records for windows seen in Time & Sales (or recorded prints).

Window times and outcomes come from each market's own fields (settlement_row), never
from its slug. Records go to us/<product>/markets/date=.../<window_start>.parquet, the
same table the live recorder writes, so a window is fetched once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

import polars as pl

from recorder.store import Store
from recorder.us_stream import settlement_row
from venues.pm_us.client import ApiError, UsClient

log = logging.getLogger(__name__)


def settled_slugs(root: Path, product: str) -> set[str]:
    files = sorted((Path(root) / "us" / product / "markets").glob("date=*/*.parquet"))
    out: set[str] = set()
    for f in files:
        out.update(pl.read_parquet(f, columns=["slug"])["slug"].to_list())
    return out


def load_markets(root: Path, product: str) -> pl.DataFrame:
    files = sorted((Path(root) / "us" / product / "markets").glob("date=*/*.parquet"))
    if not files:
        return pl.DataFrame()
    return pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed").unique(
        "slug", keep="last").sort("window_start")


@dataclass
class SettleReport:
    wanted: int = 0
    already: int = 0
    settled: int = 0
    unresolved: int = 0
    not_found: int = 0
    errors: int = 0
    error_samples: list[str] = field(default_factory=list)


async def settle(client: UsClient, root: Path, slugs: dict[str, set[str]],
                 concurrency: int = 4) -> SettleReport:
    """Fetch and store settled records for {product: slugs} that lack one."""
    rep = SettleReport()
    todo: list[str] = []
    for product, ss in slugs.items():
        have = settled_slugs(root, product)
        rep.wanted += len(ss)
        rep.already += len(ss & have)
        todo += sorted(ss - have)
    stores: dict[str, Store] = {}
    sem = asyncio.Semaphore(concurrency)

    async def one(slug: str) -> None:
        async with sem:
            try:
                m = await client.market(slug)
                row = settlement_row(m, int(time.time() * 1000))
            except ApiError as e:
                if e.status == 404:
                    rep.not_found += 1
                    return
                rep.errors += 1
                if len(rep.error_samples) < 5:
                    rep.error_samples.append(f"{slug}: {e}")
                return
            except Exception as e:  # malformed record: keep going, report it
                rep.errors += 1
                if len(rep.error_samples) < 5:
                    rep.error_samples.append(f"{slug}: {e!r}")
                return
            if row is None:
                rep.unresolved += 1
                return
            st = stores.setdefault(row["product"], Store(root, row["product"], venue="us"))
            st.write("markets", row["window_start"], pl.DataFrame([row]))
            rep.settled += 1

    await asyncio.gather(*(one(s) for s in todo))
    return rep
