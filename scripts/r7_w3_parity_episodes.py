# ruff: noqa: E501, B905, E731
import numpy as np
import polars as pl

TH = 0.0695


def fee(p, reb):
    return TH * p * (1 - p) * (1 - reb)


for c in ["btc", "eth", "sol", "xrp"]:
    mk = {
        p: pl.read_parquet(f"data/us/{c}-{p}/markets/*/*.parquet").select(
            "slug", "window_end", "price_to_beat"
        )
        for p in ["5m", "15m"]
    }
    bk = {
        p: (
            pl.scan_parquet(f"data/us/{c}-{p}/books/**/*.parquet")
            .filter(pl.col("state") == "MARKET_STATE_OPEN")
            .select("recv_ms", "slug", "best_bid", "best_ask", "bid_size", "ask_size")
            .collect()
            .sort("recv_ms")
        )
        for p in ["5m", "15m"]
    }
    pairs = mk["15m"].join(mk["5m"], on="window_end", suffix="_5").drop_nulls()
    for r in pairs.iter_rows(named=True):
        k15, k5 = r["price_to_beat"], r["price_to_beat_5"]
        if k15 == k5:
            continue
        lo, hi = r["window_end"] * 1000 - 300_000, r["window_end"] * 1000 - 1000
        a = (
            bk["15m"]
            .filter((pl.col("slug") == r["slug"]) & pl.col("recv_ms").is_between(lo - 2000, hi))
            .with_columns(ta=pl.col("recv_ms"))
        )
        b = (
            bk["5m"]
            .filter((pl.col("slug") == r["slug_5"]) & pl.col("recv_ms").is_between(lo - 2000, hi))
            .with_columns(tb=pl.col("recv_ms"))
        )
        if a.height < 50 or b.height < 50:
            continue
        g = pl.DataFrame({"t": np.arange(lo, hi, 100)})
        j = (
            g.join_asof(a.rename({"recv_ms": "t"}), on="t").join_asof(
                b.rename({"recv_ms": "t"}), on="t", suffix="_5"
            )
        ).drop_nulls()
        if k15 < k5:
            buy, bs, sell, ss = "best_ask", "ask_size", "best_bid_5", "bid_size_5"
        else:
            buy, bs, sell, ss = "best_ask_5", "ask_size_5", "best_bid", "bid_size"
        j = j.with_columns(
            gross=pl.col(sell) - pl.col(buy),
            age=pl.max_horizontal(pl.col("t") - pl.col("ta"), pl.col("t") - pl.col("tb")),
            qty=pl.min_horizontal(bs, ss),
        )
        j = j.with_columns(
            net=pl.col("gross") - fee(pl.col(buy), 0.7) - fee(pl.col(sell), 0.7),
            net0=pl.col("gross") - fee(pl.col(buy), 0.0) - fee(pl.col(sell), 0.0),
        )
        h = j.filter(pl.col("net") > 0)
        if h.height == 0:
            continue
        # episodes
        t = h["t"].to_numpy()
        br = np.r_[0, np.nonzero(np.diff(t) > 100)[0] + 1, len(t)]
        for s, e in zip(br[:-1], br[1:]):
            x = h[s:e]
            print(
                f"{c} {r['slug'][-16:]} dK={abs(k15 - k5) / k15 * 1e4:.1f}bp T-left={(r['window_end'] * 1000 - x['t'][0]) / 1000:.0f}s dur={(e - s) * 100}ms gross={x['gross'].max() * 100:.0f}c net={x['net'].max() * 100:.2f}c net_norebate={x['net0'].max() * 100:.2f}c qty={x['qty'].max():.0f} max_book_age={x['age'].max()}ms px {x[buy][0]:.2f}/{x[sell][0]:.2f}"
            )
