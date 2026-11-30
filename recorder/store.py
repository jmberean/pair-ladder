"""Parquet layout for research data. One file per window, partitioned by UTC date.

data/intl/<product>/<table>/date=YYYY-MM-DD/<window_start>.parquet
tables: markets, trades_taker, trades_all (one file per window)
        books (live recorder; one file per flush, named by first receive time in ms)
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path

import polars as pl

TABLES = ("markets", "trades_taker", "trades_all")
PER_WINDOW_TABLES = frozenset(TABLES)

TRADE_SCHEMA = {
    "transaction_hash": pl.String,
    "proxy_wallet": pl.String,
    "token_id": pl.String,
    "outcome": pl.String,
    "outcome_index": pl.Int8,
    "side": pl.String,
    "price": pl.Float64,
    "size": pl.Float64,
    "timestamp": pl.Int64,
    "window_start": pl.Int64,
}


class Store:
    def __init__(self, root: Path | str, product: str, venue: str = "intl") -> None:
        self.base = Path(root) / venue / product

    def path(self, table: str, window_start: int, name: str | None = None) -> Path:
        day = datetime.fromtimestamp(window_start, UTC).strftime("%Y-%m-%d")
        return self.base / table / f"date={day}" / f"{name or window_start}.parquet"

    def has_window(self, window_start: int) -> bool:
        return all(self.path(t, window_start).exists() for t in TABLES)

    def write(self, table: str, window_start: int, df: pl.DataFrame,
              name: str | None = None) -> Path:
        """Atomic write: a crash never leaves a partial file that looks complete."""
        p = self.path(table, window_start, name)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".parquet.tmp")
        df.write_parquet(tmp, compression="zstd", statistics=True)
        os.replace(tmp, p)
        return p

    def write_window(self, window_start: int, market: dict, taker: list[dict],
                     all_: list[dict]) -> None:
        # Trades first, market last: has_window() is true only after all three exist.
        self.write("trades_taker", window_start, pl.DataFrame(taker, schema=TRADE_SCHEMA))
        self.write("trades_all", window_start, pl.DataFrame(all_, schema=TRADE_SCHEMA))
        self.write("markets", window_start, pl.DataFrame([market]))

    def files(self, table: str, start_ts: int | None = None, end_ts: int | None = None
              ) -> list[Path]:
        """Files of a table, optionally only those whose window lies in [start, end).

        Per-window tables are named <window_start>.parquet, so the range is applied to
        file names before anything is read. Other tables (live recorders) are named by
        first receive time in ms and are selected by date partition only.
        """
        root = self.base / table
        if start_ts is None and end_ts is None:
            return sorted(root.glob("date=*/*.parquet"))
        lo = start_ts if start_ts is not None else 0
        hi = end_ts if end_ts is not None else 2**62
        out = []
        for d in sorted(root.glob("date=*")):
            day = int(datetime.strptime(d.name[5:], "%Y-%m-%d").replace(tzinfo=UTC).timestamp())
            if day + 86400 <= lo or day >= hi:
                continue
            for f in sorted(d.glob("*.parquet")):
                stem = f.stem
                if table in PER_WINDOW_TABLES and stem.isdigit() and not lo <= int(stem) < hi:
                    continue
                out.append(f)
        return out

    def scan(self, table: str, start_ts: int | None = None, end_ts: int | None = None
             ) -> pl.LazyFrame:
        files = self.files(table, start_ts, end_ts)
        if not files:
            raise FileNotFoundError(f"no {table} data under {self.base} in range")
        if table in PER_WINDOW_TABLES:
            return pl.scan_parquet(files)
        # Live recorder files can disagree on a column's type: a feed that had not
        # synced when a file was written leaves an all-null column there.
        return pl.concat([pl.scan_parquet(f) for f in files], how="diagonal_relaxed")

    def load(self, table: str, start_ts: int | None = None, end_ts: int | None = None
             ) -> pl.DataFrame:
        lf = self.scan(table, start_ts, end_ts)
        if table in PER_WINDOW_TABLES:
            if start_ts is not None:
                lf = lf.filter(pl.col("window_start") >= start_ts)
            if end_ts is not None:
                lf = lf.filter(pl.col("window_start") < end_ts)
        return lf.collect()
