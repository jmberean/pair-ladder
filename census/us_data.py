"""Loading one Polymarket US trading day for the census: Time & Sales fills, recorded
prints (with sides) and recorded books. A trading day runs 17:00 to 17:00 ET and is
named by its end date, like the Time & Sales files."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import polars as pl

from recorder import tns as tns_mod
from recorder.store import Store

ET = ZoneInfo("America/New_York")
PRINT_COLS = ["slug", "trade_ms", "trade_ns", "price", "qty", "taker_buys_up", "taker_side",
              "maker_action", "taker_action", "trade_id"]
BOOK_COLS = ["slug", "server_ms", "best_bid", "best_ask"]


def day_bounds(day: str) -> tuple[int, int]:
    """[start, end) epoch seconds of trading day `day` (YYYY-MM-DD)."""
    d = datetime.fromisoformat(day).replace(tzinfo=ET)
    end = d.replace(hour=17)
    start = (d - timedelta(days=1)).replace(hour=17)
    return int(start.timestamp()), int(end.timestamp())


def _scan(store: Store, table: str, lo: int, hi: int, cols: list[str]) -> pl.DataFrame:
    try:
        lf = store.scan(table, lo, hi)
    except FileNotFoundError:
        return pl.DataFrame()
    have = lf.collect_schema().names()
    return lf.select([c for c in cols if c in have]).collect()


def load_prints(root: Path, product: str, lo: int, hi: int) -> pl.DataFrame:
    df = _scan(Store(root, product, venue="us"), "trades", lo, hi, PRINT_COLS)
    if df.is_empty():
        return df
    for c in PRINT_COLS:
        if c not in df.columns:
            df = df.with_columns(pl.lit(None).alias(c))
    # prints parsed before taker_buys_up existed carry taker_side only
    df = df.with_columns(taker_buys_up=pl.coalesce(
        pl.col("taker_buys_up").cast(pl.Boolean),
        pl.when(pl.col("taker_side") == "ORDER_SIDE_BUY").then(True)
        .when(pl.col("taker_side") == "ORDER_SIDE_SELL").then(False)))
    df = df.with_columns(trade_ns=pl.col("trade_ns").cast(pl.Int64),
                         trade_ms=pl.col("trade_ms").cast(pl.Int64))
    df = dedupe_prints(df)
    return df.filter(pl.col("trade_ms").is_between(lo * 1000, hi * 1000 - 1))


def dedupe_prints(df: pl.DataFrame) -> pl.DataFrame:
    """One row per venue trade, first occurrence kept, file order preserved. A reconnect can
    replay a print the recorder already parsed (audit #37); the venue's trade id is the stable
    identity. Rows without an id are kept as they are."""
    if "trade_id" not in df.columns or df.is_empty():
        return df
    keep = pl.col("trade_id").is_null() | pl.struct(["slug", "trade_id"]).is_first_distinct()
    return df.filter(keep)


LEVEL_COLS = ["bid_px", "bid_sz", "ask_px", "ask_sz"]


def load_books(root: Path, product: str, lo: int, hi: int, levels: bool = False
               ) -> pl.DataFrame:
    cols = BOOK_COLS + (LEVEL_COLS if levels else [])
    df = _scan(Store(root, product, venue="us"), "books", lo, hi, cols)
    if df.is_empty():
        return df
    return df.filter(pl.col("server_ms").is_between(lo * 1000 - 5000, hi * 1000))


def day_loader(root: Path, product: str):
    def load_day(day: str) -> tuple[pl.DataFrame, pl.DataFrame, pl.DataFrame]:
        lo, hi = day_bounds(day)
        return (tns_mod.load(root, product, day, day), load_prints(root, product, lo, hi),
                load_books(root, product, lo, hi))
    return load_day
