# ruff: noqa: E501, E702
"""Gemini round 7 idea D / section 3 event taker: in the last 30 s of BTC 5m windows, buy at
the ask <= 0.99 when the model (with locked-in prints) says p > 0.996 (mirror: sell at the bid
>= 0.01 when p < 0.004). One trigger per window and side, first second it fires. 1 contract,
fee $0.00 at these prices (half-even rounding). Win rate vs price paid."""
import numpy as np
import polars as pl

from analytics.tape import load_tape

for thr in (0.996, 0.99, 0.98):
    T = load_tape("data", "btc-5m")
    pnl, n = [], 0
    for w in T.windows:
        if w.up_won is None:
            continue
        b = w.books.filter(pl.col("best_bid").is_not_null() & pl.col("best_ask").is_not_null())
        t, bid, ask = b["recv_ms"].to_numpy(), b["best_bid"].to_numpy(), b["best_ask"].to_numpy()
        y = float(w.up_won)
        done = set()
        for s in range(w.grid_s.size - 30, w.grid_s.size - 1):
            pm = w.p_model[s]
            if np.isnan(pm):
                continue
            i = np.searchsorted(t, (w.start + s + 1) * 1000) - 1
            if i < 0:
                continue
            if "buy" not in done and pm > thr and ask[i] <= 0.99:
                pnl.append(y - ask[i]); done.add("buy")
            if "sell" not in done and pm < 1 - thr and bid[i] >= 0.01:
                pnl.append(bid[i] - y); done.add("sell")
        n += 1
    p = np.array(pnl) * 100
    print(f"thr {thr}: windows {n}, triggers {p.size}, mean {p.mean():+.2f}c, losses {(p < -50).sum()}, "
          f"mean price paid edge {np.mean(np.abs(p[p > -50])) if p.size else 0:.2f}c")
