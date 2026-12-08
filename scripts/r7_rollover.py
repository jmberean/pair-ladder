# ruff: noqa: E501, B905, E731
import numpy as np
import polars as pl

from analytics.tape import load_tape

T = load_tape("data", "btc-5m")
print("windows", len(T.windows))
rows = []
for w in T.windows:
    if w.up_won is None:
        continue
    b = w.books.filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
    for s in (1, 2, 3, 5, 10):
        t = (w.start + s) * 1000
        x = b.filter(pl.col("recv_ms") <= t)
        if x.height == 0:
            continue
        bid, ask = x["best_bid"][-1], x["best_ask"][-1]
        pm = w.p_model[s] if s < len(w.p_model) else np.nan
        if np.isnan(pm):
            continue
        rows.append(
            dict(slug=w.slug, s=s, pm=pm, bid=bid, ask=ask, mid=(bid + ask) / 2, y=float(w.up_won))
        )
d = pl.DataFrame(rows)
fee = lambda p: 0.0695 * p * (1 - p)
for s in (1, 2, 3, 5, 10):
    x = d.filter(pl.col("s") == s)
    big = x.filter((pl.col("pm") - 0.5).abs() >= 0.04)
    buy = x.filter(pl.col("pm") > pl.col("ask") + fee(pl.col("ask")) * 0.3)
    sell = x.filter(pl.col("pm") < pl.col("bid") - fee(pl.col("bid")) * 0.3)
    pnl = list((buy["y"] - buy["ask"] - fee(buy["ask"])).to_numpy()) + list(
        (sell["bid"] - sell["y"] - fee(sell["bid"])).to_numpy()
    )
    print(
        f"t={s}s n={x.height} |pm-.5|>=4c: {big.height}, mean|pm-mid| {np.mean(np.abs((x['pm'] - x['mid']).to_numpy())) * 100:.2f}c, corr(pm,mid) {np.corrcoef(x['pm'].to_numpy(), x['mid'].to_numpy())[0, 1]:.3f}; "
        f"cross triggers {len(pnl)}, mean settle pnl unrebated {np.mean(pnl) * 100 if pnl else 0:.2f}c sd {np.std(pnl) * 100 if pnl else 0:.0f}c; mean spread {np.mean((x['ask'] - x['bid']).to_numpy()) * 100:.1f}c"
    )
