# ruff: noqa: E501, B905, E731
import numpy as np
import polars as pl

TH = 0.0695


def fee(p, reb):
    return TH * p * (1 - p) * (1 - reb)  # per contract, before cent rounding


for c in ["btc", "eth", "sol", "xrp"]:
    mk = {
        p: pl.read_parquet(f"data/us/{c}-{p}/markets/*/*.parquet").select(
            "slug", "window_start", "window_end", "price_to_beat"
        )
        for p in ["5m", "15m"]
    }
    bk = {}
    for p in ["5m", "15m"]:
        b = (
            pl.scan_parquet(f"data/us/{c}-{p}/books/**/*.parquet")
            .filter(pl.col("state") == "MARKET_STATE_OPEN")
            .select("recv_ms", "slug", "best_bid", "best_ask", "bid_size", "ask_size")
            .collect()
        )
        bk[p] = b.join(mk[p], on="slug").sort("recv_ms")
    pairs = (
        mk["15m"]
        .join(mk["5m"], on="window_end", suffix="_5")
        .drop_nulls(["price_to_beat", "price_to_beat_5"])
    )
    nwin = nviol = 0
    viol_frames = 0
    edges = []
    mid_inv = []
    wins_viol = set()
    for r in pairs.iter_rows(named=True):
        lo, hi = r["window_end"] * 1000 - 300_000, r["window_end"] * 1000 - 1000
        a = bk["15m"].filter((pl.col("slug") == r["slug"]) & pl.col("recv_ms").is_between(lo, hi))
        b = bk["5m"].filter((pl.col("slug") == r["slug_5"]) & pl.col("recv_ms").is_between(lo, hi))
        if a.height < 50 or b.height < 50:
            continue
        nwin += 1
        g = pl.DataFrame({"t": np.arange(lo, hi, 100)})
        j = (
            g.join_asof(
                a.rename({"recv_ms": "t"}).select(
                    "t", "best_bid", "best_ask", "bid_size", "ask_size"
                ),
                on="t",
                tolerance=1000,
            ).join_asof(
                b.rename({"recv_ms": "t"}).select(
                    "t", "best_bid", "best_ask", "bid_size", "ask_size"
                ),
                on="t",
                tolerance=1000,
                suffix="_5",
            )
        ).drop_nulls()
        if j.height == 0:
            continue
        k15, k5 = r["price_to_beat"], r["price_to_beat_5"]
        if k15 < k5:  # U15 >= U5: buy 15 at ask, sell 5 at bid
            e = j["best_bid_5"] - j["best_ask"]
            f = fee(j["best_ask"], 0.7) + fee(j["best_bid_5"], 0.7)
            mi = (j["best_bid_5"] + j["best_ask_5"]) / 2 - (j["best_bid"] + j["best_ask"]) / 2
        elif k15 > k5:
            e = j["best_bid"] - j["best_ask_5"]
            f = fee(j["best_ask_5"], 0.7) + fee(j["best_bid"], 0.7)
            mi = (j["best_bid"] + j["best_ask"]) / 2 - (j["best_bid_5"] + j["best_ask_5"]) / 2
        else:
            continue
        net = (e - f).to_numpy()
        hit = net > 0
        if hit.any():
            wins_viol.add(r["slug"])
            viol_frames += hit.sum()
            edges += list(net[hit])
        mid_inv.append(mi.to_numpy().max())
    hours = nwin * 5 / 60
    print(
        f"{c}: W3 windows {nwin} (~{hours:.1f} h of W3), windows with a net-positive strict inversion {len(wins_viol)}, frames {viol_frames} (100ms), "
        f"net edge c p50/max {np.median(edges) * 100 if edges else 0:.2f}/{max(edges) * 100 if edges else 0:.2f}; "
        f"max mid inversion per window c p50/p90 {np.median(mid_inv) * 100:.2f}/{np.percentile(mid_inv, 90) * 100:.2f}"
    )
