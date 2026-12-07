"""Run from the repo root: uv run python scripts/us_census_cuts.py

Two cuts of the US census data (Nov 22 to Dec 5 trading days), all makers, inferred sides:
  A. idea #3: far tails (p <= 0.10 or p >= 0.90) in the last 90 s vs earlier
  B. open question 13: before vs after Nov 26 02:45 UTC (fee page note, Nov 25 21:45 ET)
Maker edge = sum(maker P&L) / sum(contracts), in cents; 95% window bootstrap.
Fills are cached under data/us/_cache/ after the first run.
"""
import sys
from pathlib import Path

import numpy as np
import polars as pl

from census.us_census import day_inputs, fee_programs, trading_days, us_markets_frame
from census.us_data import day_loader
from config import loader
from recorder.us_settle import load_markets

START, END = 1795298400, 1796508000          # 2026-11-21 22:00 to 2026-12-05 22:00 UTC
BREAK = 1795661100                            # 2026-11-26 02:45 UTC = Nov 25 21:45 ET
cfg = loader.load("live_us")
root = Path(cfg["record"]["data_root"])
here = root / "us" / "_cache"   # fills cache; data/ is gitignored
here.mkdir(parents=True, exist_ok=True)


def fills_for(product: str) -> pl.DataFrame:
    cache = here / f"fills_{product}.parquet"
    if cache.exists():
        return pl.read_parquet(cache)
    mk = us_markets_frame(load_markets(root, product).filter(
        pl.col("window_start").is_between(START, END - 1)), fee_programs(cfg))
    load_day = day_loader(root, product)
    out = []
    for day in trading_days(START, END):
        tns, prints, books = load_day(day)
        if tns.is_empty():
            continue
        f, _ = day_inputs(tns, mk, prints, books, (5,))
        if not f.is_empty():
            out.append(f.select("ts_ns", "window_start", "window_end", "price", "qty",
                                "taker_buys_up", "up_won", "side_source"))
        print(product, day, "fills", f.height, file=sys.stderr)
    df = pl.concat(out).filter(pl.col("taker_buys_up").is_not_null()
                               & pl.col("up_won").is_not_null())
    df = df.with_columns(
        left=pl.col("window_end") - pl.col("ts_ns") // 1_000_000_000,
        pnl=pl.when(pl.col("taker_buys_up"))
        .then(pl.col("qty") * (pl.col("price") - pl.col("up_won").cast(pl.Float64)))
        .otherwise(pl.col("qty") * (pl.col("up_won").cast(pl.Float64) - pl.col("price"))))
    df.write_parquet(cache)
    return df


def edge(df: pl.DataFrame, reps: int = 2000, seed: int = 7) -> str:
    w = df.group_by("window_start").agg(pl.col("pnl").sum(), pl.col("qty").sum())
    if w.height < 20:
        return f"n/a ({w.height} windows)"
    pnl, q = w["pnl"].to_numpy(), w["qty"].to_numpy()
    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(q), size=(reps, len(q)))
    bs = pnl[idx].sum(1) / q[idx].sum(1) * 100
    lo, hi = np.percentile(bs, [2.5, 97.5])
    return (f"{pnl.sum() / q.sum() * 100:+.2f}c [{lo:+.2f}, {hi:+.2f}]  "
            f"{w.height:5d} windows, {q.sum():,.0f} contracts")


for product in ("btc-5m", "btc-15m"):
    df = fills_for(product)
    tail = (pl.col("price") <= 0.10) | (pl.col("price") >= 0.90)
    target = (pl.col("price").is_between(0.2, 0.8)) & (pl.col("left") > 15)
    print(f"\n=== {product} ({df.height:,} sided fills)")
    print("A. Far tails (p <= 0.10 or >= 0.90), all makers")
    late = pl.col("left") <= 90
    print("   last 90 s          ", edge(df.filter(tail & late)))
    print("   last 90 s, p<=0.10 ", edge(df.filter((pl.col("price") <= 0.10) & late)))
    print("   last 90 s, p>=0.90 ", edge(df.filter((pl.col("price") >= 0.90) & late)))
    print("   earlier            ", edge(df.filter(tail & ~late)))
    print("B. Split at Nov 26 02:45 UTC (fee page note)")
    for lab, cond in (("before", pl.col("window_start") < BREAK),
                      ("after ", pl.col("window_start") >= BREAK)):
        print(f"   {lab} E2 target ", edge(df.filter(cond & target)))
        print(f"   {lab} all fills ", edge(df.filter(cond)))
