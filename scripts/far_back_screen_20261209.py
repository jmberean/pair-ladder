# ruff: noqa: E501, E702
"""Far-behind-the-touch screen (outside review exp 5, Dec 9).

Opening quotes rest `far_back_c` cents behind the best price of others and are re-priced only
when that target moves `far_back_deadband_c` or more. Per variant, on Dec 7 and Dec 8 (sim, live
posture otherwise): fills per day, maker fills' 30 s markout (venue mid 30 s later vs fill price,
in our favour +) and settlement markout, window P&L and win share. Kill (review): < 20 fills a day
or 30 s markout <= 0.

    nice -n 19 uv run python scripts/far_back_screen_20261209.py
"""
from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace

import numpy as np

sys.path.insert(0, "scripts")
import room_bench as rb  # noqa: E402

DAYS = ["2026-12-07", "2026-12-08"]
VARIANTS = {"live": {}, "back4_db3": {"far_back_c": 4.0, "far_back_deadband_c": 3.0},
            "back6_db3": {"far_back_c": 6.0, "far_back_deadband_c": 3.0},
            "back8_db5": {"far_back_c": 8.0, "far_back_deadband_c": 5.0},
            "back10_db5": {"far_back_c": 10.0, "far_back_deadband_c": 5.0}}


def run(args):
    day, name = args
    import sim_sweep_20261208 as sw

    from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window
    from strategy.live.risk import Risk
    p = replace(sw.base_params(), **rb.FEE)
    cfg = replace(BacktestConfig(params=p), **{k: getattr(p, k) for k in rb.SHARED}, **VARIANTS[name])
    ds = load_dec6_dataset(sw.ROOT / "data", day=day)
    i0, arr, gaps = sw.extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    risk, wins, mk30, mks = Risk(p), [], [], []
    for r in ds.windows.iter_rows(named=True):
        ws, we = int(r["window_start"]), int(r["window_end"])
        if any(a < we and b > ws - 600 for a, b in gaps):
            continue
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if bk is None or fl is None:
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        up = bool(r["up_won"])
        w = simulate_window(bk, fl, slug=slug, window_start=ws, window_end=we, k=k, up_won=up,
                            index_prints=ds.index_prints, spot_updates=ds.spot_updates, config=cfg, risk=risk)
        t = bk["recv_ms"].to_numpy()
        mid = ((bk["best_bid"] + bk["best_ask"]) / 2).to_numpy()
        for f in w.fills:
            if f.is_exit:
                continue
            sgn = 1 if f.maker_buys_up else -1
            i = np.searchsorted(t, f.ts_ns // 1_000_000 + 30_000)
            if i < len(t) and not np.isnan(mid[i]):
                mk30.append(100 * sgn * (mid[i] - f.price))
            mks.append(100 * sgn * ((1.0 if up else 0.0) - f.price))
        wins.append((w.net_settlement_pnl, len(w.fills)))
    return day, name, wins, mk30, mks


def main():
    jobs = [(d, n) for d in DAYS for n in VARIANTS]
    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(run, jobs))
    R = {(d, n): (w, m, s) for d, n, w, m, s in res}
    print("variant      day    fills  30s mk c [95%]          settle mk c   traded  win%   mean c/window")
    for n in VARIANTS:
        for d in DAYS:
            w, m, s = R[(d, n)]
            pnl = np.array([x[0] for x in w]); fills = np.array([x[1] for x in w])
            tr = fills > 0
            m = np.array(m)
            ci = (np.percentile([m[np.random.default_rng(i).integers(0, len(m), len(m))].mean() for i in range(500)], [2.5, 97.5])
                  if len(m) > 1 else [np.nan, np.nan])
            print(f"{n:12} {d[5:]}  {len(s):5d}  {m.mean() if len(m) else np.nan:+6.2f} [{ci[0]:+.2f}, {ci[1]:+.2f}]   {np.mean(s) if s else np.nan:+6.2f}      "
                  f"{tr.sum():4d}  {100 * np.mean(pnl[tr] > 0) if tr.any() else np.nan:4.0f}   {100 * pnl.mean():+6.2f}")


if __name__ == "__main__":
    main()
