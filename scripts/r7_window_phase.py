# ruff: noqa: E501, B905, E731
"""Gemini round 7, 'quote very early': touch-maker markouts on stream prints (exact taker sides)
by window phase, near the money (|p - 0.5| < 0.15). Same biases as stream_maker_screen.py."""

import sys

import polars as pl

sys.path.insert(0, "scripts")
import glob

from stream_maker_screen import _read, boot

for product in ["btc-5m", "eth-5m", "sol-5m", "xrp-5m"]:
    dur = 300
    tr = (
        _read(product, "trades")
        .filter(pl.col("taker_buys_up").is_not_null())
        .select("slug", "window_start", "trade_ms", "price", "qty", "taker_buys_up")
    )
    files = sorted(glob.glob(f"data/us/{product}/books/**/*.parquet", recursive=True))
    bk = (
        pl.scan_parquet(files)
        .select("slug", "recv_ms", "state", "best_bid", "best_ask")
        .filter(pl.col("state") == "MARKET_STATE_OPEN")
        .drop_nulls(["best_bid", "best_ask"])
        .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2)
        .select("slug", "recv_ms", "mid")
        .collect()
        .sort("recv_ms")
    )
    mk = (
        _read(product, "markets")
        .filter(pl.col("up_won").is_not_null())
        .unique("slug")
        .select("slug", "window_end", "up_won")
    )
    t = (
        tr.filter(pl.col("slug").is_in(bk["slug"].unique().implode()))
        .join(mk, on="slug")
        .with_columns(el=pl.col("trade_ms") / 1000 - pl.col("window_start"))
    )
    t = t.filter(
        ((pl.col("price") - 0.5).abs() < 0.15) & (pl.col("el") >= 3) & (pl.col("el") <= dur - 15)
    ).sort("trade_ms")
    t = (
        t.with_columns((pl.col("trade_ms") + 30_000).alias("_t"))
        .sort("_t")
        .join_asof(
            bk.rename({"recv_ms": "_t", "mid": "m30"}), on="_t", by="slug", check_sortedness=False
        )
        .drop("_t")
    )
    t = t.with_columns(
        mo30=pl.when(pl.col("taker_buys_up"))
        .then(pl.col("qty") * (pl.col("price") - pl.col("m30")))
        .otherwise(pl.col("qty") * (pl.col("m30") - pl.col("price")))
    )
    row = [product]
    for name, lo, hi in (("t<60", 3, 60), ("60-240", 60, 240), ("240+", 240, 300)):
        s = t.filter(pl.col("el").is_between(lo, hi, closed="left"))
        g = s.group_by("slug").agg(pl.col("qty").sum(), pl.col("mo30").sum())
        e, a, b = boot(g["mo30"].fill_null(0).to_list(), g["qty"].to_list())
        row.append(
            f"{name}: {100 * e:+.2f} [{100 * a:+.2f}, {100 * b:+.2f}] ({int(g['qty'].sum())} c, {g.height} w)"
        )
    print(" | ".join(row))
