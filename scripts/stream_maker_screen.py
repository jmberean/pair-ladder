"""Screen: maker P&L on stream prints (exact taker sides), books-era windows, per product.

Every print the public stream carries with its taker side, inside the quoting band
(|p - 0.5| in 0.18..0.42), 10 s after the open to 15 s before the end, in windows with
recorded books. Maker P&L per contract at settlement and markouts on the book mid at 5 and
30 s (settlement past the window end), window-clustered bootstrap.

Biased, not a gate: the stream misses the fills between direct-access parties (32 to 43% of
BTC volume, 45 to 85% on the alts), likely the informed ones, so this overstates maker edge.

    uv run python scripts/stream_maker_screen.py
"""

from __future__ import annotations

import glob

import numpy as np
import polars as pl

PRODUCTS = ["btc-5m", "btc-15m", "eth-5m", "eth-15m", "xrp-5m", "sol-5m", "xrp-15m", "sol-15m"]
RNG = np.random.default_rng(20261207)


def boot(num_w: list[float], den_w: list[float], reps: int = 2000) -> tuple[float, ...]:
    """Ratio of sums with a window-clustered bootstrap 95% interval."""
    num, den = np.array(num_w), np.array(den_w)
    if den.sum() == 0:
        return (np.nan,) * 3
    idx = RNG.integers(0, num.size, (reps, num.size))
    b = num[idx].sum(1) / np.maximum(den[idx].sum(1), 1e-9)
    return (num.sum() / den.sum(), *np.percentile(b, [2.5, 97.5]))


def _read(product: str, table: str) -> pl.DataFrame:
    files = sorted(glob.glob(f"data/us/{product}/{table}/**/*.parquet", recursive=True))
    return pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")


def screen(product: str) -> dict:
    dur = 900 if product.endswith("15m") else 300
    tr = (_read(product, "trades").filter(pl.col("taker_buys_up").is_not_null())
          .select("slug", "window_start", "trade_ms", "price", "qty", "taker_buys_up"))
    files = sorted(glob.glob(f"data/us/{product}/books/**/*.parquet", recursive=True))
    bk = (pl.scan_parquet(files).select("slug", "recv_ms", "state", "best_bid", "best_ask")
          .filter(pl.col("state") == "MARKET_STATE_OPEN").drop_nulls(["best_bid", "best_ask"])
          .with_columns(mid=(pl.col("best_bid") + pl.col("best_ask")) / 2)
          .select("slug", "recv_ms", "mid").collect().sort("recv_ms"))
    mk = (_read(product, "markets").filter(pl.col("up_won").is_not_null()).unique("slug")
          .select("slug", "window_end", "up_won"))
    booked = bk["slug"].unique().implode()
    t = (tr.filter(pl.col("slug").is_in(booked)).join(mk, on="slug")
         .with_columns(el=pl.col("trade_ms") / 1000 - pl.col("window_start")))
    in_band = (pl.col("price") - 0.5).abs().round(9).is_between(0.18, 0.42)
    t = t.filter(in_band & (pl.col("el") >= 10) & (pl.col("el") <= dur - 15)).sort("trade_ms")
    won = pl.col("up_won").cast(pl.Float64)
    for h in (5, 30):
        t = (t.with_columns((pl.col("trade_ms") + h * 1000).alias("_t")).sort("_t")
             .join_asof(bk.rename({"recv_ms": "_t", "mid": f"m{h}"}), on="_t", by="slug",
                        strategy="backward", check_sortedness=False).drop("_t"))
        ended = pl.col("trade_ms") + h * 1000 >= pl.col("window_end") * 1000
        p = pl.when(ended).then(won).otherwise(pl.col(f"m{h}"))
        t = t.with_columns(pl.when(pl.col("taker_buys_up"))
                           .then(pl.col("qty") * (pl.col("price") - p))
                           .otherwise(pl.col("qty") * (p - pl.col("price"))).alias(f"mo{h}"))
    t = t.with_columns(settle=pl.when(pl.col("taker_buys_up"))
                       .then(pl.col("qty") * (pl.col("price") - won))
                       .otherwise(pl.col("qty") * (won - pl.col("price"))))
    g = t.group_by("slug").agg(pl.col("qty").sum(), pl.col("settle").sum(),
                               pl.col("mo5").sum(), pl.col("mo30").sum())
    out = {"product": product, "windows": g.height, "contracts": int(g["qty"].sum())}
    for c in ("settle", "mo5", "mo30"):
        e, lo, hi = boot(g[c].fill_null(0).to_list(), g["qty"].to_list())
        out[c] = f"{100 * e:+.2f} [{100 * lo:+.2f}, {100 * hi:+.2f}]"
    return out


if __name__ == "__main__":
    with pl.Config(tbl_rows=20, tbl_width_chars=140):
        print(pl.DataFrame([screen(p) for p in PRODUCTS]))
