# ruff: noqa: E501, B905, E731
"""Gemini round 7 idea E: do Polymarket BTC 5m venue jumps lead the alt 5m books?
Triggers: BTC 5m mid moves >= 4c within 300 ms (pre-jump mid 0.15..0.85), 10 s refractory.
Alt 5m mid (same window) change from t0 - 500 ms at lags, sign-adjusted to the BTC jump,
on local receive time (all books from one us-record connection). Cents."""

import numpy as np
import polars as pl

OPEN = "MARKET_STATE_OPEN"


def books(p):
    return (
        pl.scan_parquet(f"data/us/{p}/books/**/*.parquet")
        .filter(
            (pl.col("state") == OPEN)
            & pl.col("best_bid").is_not_null()
            & pl.col("best_ask").is_not_null()
        )
        .select(
            "recv_ms", "window_start", ((pl.col("best_bid") + pl.col("best_ask")) / 2).alias("mid")
        )
        .collect()
        .sort("recv_ms")
    )


def asof(t, v, q):
    i = np.searchsorted(t, q, side="right") - 1
    return np.where(i >= 0, v[np.clip(i, 0, None)], np.nan)


b = books("btc-5m")
LAGS = [-500, -200, -100, 0, 100, 200, 500, 1000, 2000, 5000]
for alt in ("eth-5m", "sol-5m", "xrp-5m"):
    a = books(alt)
    res = []
    for ws, g in b.partition_by("window_start", as_dict=True).items():
        ag = a.filter(pl.col("window_start") == ws[0])
        if ag.height < 100:
            continue
        t, m = g["recv_ms"].to_numpy(), g["mid"].to_numpy()
        ta, ma = ag["recv_ms"].to_numpy(), ag["mid"].to_numpy()
        m03 = asof(t, m, t - 300)
        last = -(10**15)
        for k in np.nonzero((np.abs(m - m03) >= 0.04 - 1e-9) & (m03 > 0.15) & (m03 < 0.85))[0]:
            if (
                t[k] - last < 10_000
                or t[k] < ws[0] * 1000 + 5000
                or t[k] > ws[0] * 1000 + 295_000 - 5000
            ):
                continue
            last = t[k]
            s = np.sign(m[k] - m03[k])
            base = asof(ta, ma, t[k] - 500)
            res.append(
                [s * (asof(ta, ma, t[k] + L) - base) * 100 for L in LAGS]
                + [s * (m[k] - asof(t, m, t[k] - 500)) * 100]
            )
    r = np.array(res, dtype=float)
    r = r[~np.isnan(r).any(axis=1)]
    print(
        alt,
        "n",
        len(r),
        "BTC jump c",
        round(r[:, -1].mean(), 2),
        " alt move c at lags",
        dict(zip(LAGS, np.round(r[:, :-1].mean(0), 2))),
        " share of +1s move by +100ms",
        round(r[:, 4].mean() / r[:, 7].mean(), 2) if r[:, 7].mean() else None,
    )
