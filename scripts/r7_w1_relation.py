# ruff: noqa: E501, E702
"""Gemini round 7 bonus: in W1 the 15m window and its first 5m window share the open (same K),
so the 15m Up price should sit closer to 0.50 than the 5m one (more time left, same strike;
model-dependent, not an arbitrage). Count frames where the 15m mid is further from 0.50 than
the 5m mid by more than both half-spreads, and whether K matches."""
import numpy as np
import polars as pl

OPEN = "MARKET_STATE_OPEN"
for c in ["btc", "eth", "sol", "xrp"]:
    mk = {p: pl.read_parquet(f"data/us/{c}-{p}/markets/*/*.parquet").select("slug", "window_start", "price_to_beat").unique("slug") for p in ["5m", "15m"]}
    bk = {p: pl.scan_parquet(f"data/us/{c}-{p}/books/**/*.parquet").filter((pl.col("state") == OPEN) & pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null()).select("recv_ms", "slug", "best_bid", "best_ask").collect().sort("recv_ms") for p in ["5m", "15m"]}
    pairs = mk["15m"].join(mk["5m"], on="window_start", suffix="_5").drop_nulls()
    keq = (pairs["price_to_beat"] == pairs["price_to_beat_5"]).mean()
    nw = viol_w = 0
    fr = vf = 0
    for r in pairs.iter_rows(named=True):
        lo, hi = r["window_start"] * 1000 + 10_000, r["window_start"] * 1000 + 240_000
        a = bk["15m"].filter((pl.col("slug") == r["slug"]) & pl.col("recv_ms").is_between(lo, hi))
        b = bk["5m"].filter((pl.col("slug") == r["slug_5"]) & pl.col("recv_ms").is_between(lo, hi))
        if a.height < 50 or b.height < 50:
            continue
        g = pl.DataFrame({"t": np.arange(lo, hi, 500)})
        j = g.join_asof(a.rename({"recv_ms": "t"}), on="t").join_asof(b.rename({"recv_ms": "t"}), on="t", suffix="_5").drop_nulls()
        if j.height == 0:
            continue
        nw += 1
        d15 = ((j["best_bid"] + j["best_ask"]) / 2 - 0.5).abs()
        d5 = ((j["best_bid_5"] + j["best_ask_5"]) / 2 - 0.5).abs()
        slack = (j["best_ask"] - j["best_bid"]) / 2 + (j["best_ask_5"] - j["best_bid_5"]) / 2
        v = (d15 - d5 > slack + 1e-9).to_numpy()
        fr += len(v); vf += v.sum(); viol_w += v.any()
    print(f"{c}: K equal in {keq:.0%} of pairs; W1 windows {nw}; frames with 15m further from 0.50 beyond spreads {vf}/{fr} ({vf / max(fr, 1):.1%}), in {viol_w} windows")
