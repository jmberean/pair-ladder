# ruff: noqa: E501
"""What separates winning from losing windows? (goal: a higher share of profitable windows)

Live posture in the sim (band exception, T-90 flatten, fee 0.11), Dec 6 to 8. Per window: P&L,
fills, round trip vs leftover, plus features known BEFORE the window opens (pre-window realized
vol 5 and 30 min, hour ET, previous window's |move|, previous window's T&S print count, start-of-
window spread and |mid - 0.5|) and, for diagnosis only, in-window features (realized vol, |final
index - K|). Win rate by feature tercile on Dec 7 (explore) and Dec 8 (confirm); Dec 6 shown too.
Output: reports/window_features_20261209.parquet + text summary.

    nice -n 19 uv run python scripts/window_features_20261209.py
"""
from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import numpy as np
import polars as pl

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window  # noqa: E402
from strategy.live.risk import Risk  # noqa: E402

DAYS = ["2026-12-06", "2026-12-07", "2026-12-08"]
LIVE = ({"api_taker_theta": 0.11, "taker_rebate": 0.0}, {"reduce_outside_band": True, "flatten_at_s": 90.0})


def lvol(arr: np.ndarray, i0: int, a: int, b: int) -> float:
    x = arr[max(a - i0, 0):max(b - i0, 0)]
    x = x[np.isfinite(x)]
    if len(x) < 10:
        return float("nan")
    r = np.diff(np.log(x)) * 1e4
    return float(np.sqrt(np.sum(r * r) / len(r) * 60))  # bp per sqrt(min)


def day_rows(day: str) -> list[dict]:
    params = replace(sw.base_params(), **LIVE[0])
    config = replace(BacktestConfig(params=params), **LIVE[1])
    ds = load_dec6_dataset(sw.ROOT / "data", day=day)
    i0, arr, gaps = sw.extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    risk = Risk(params)
    rows, prev = [], None
    for r in ds.windows.iter_rows(named=True):
        ws, we = int(r["window_start"]), int(r["window_end"])
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if any(a < we and b > ws - 1800 for a, b in gaps) or bk is None or fl is None:
            prev = None
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        w = simulate_window(bk, fl, slug=slug, window_start=ws, window_end=we, k=k,
                            up_won=bool(r["up_won"]), index_prints=ds.index_prints,
                            spot_updates=ds.spot_updates, config=config, risk=risk)
        a = w.attribution
        b20 = bk.filter(pl.col("server_ms") <= ws * 1000 + 20_000).tail(1)
        bb = b20["best_bid"].item() if len(b20) else None
        ba = b20["best_ask"].item() if len(b20) else None
        mid = (bb + ba) / 2 if bb is not None and ba is not None else float("nan")
        ix_end = arr[we - 1 - i0] if 0 <= we - 1 - i0 < len(arr) else float("nan")
        prev_move = abs(np.log(arr[ws - i0] / arr[ws - 300 - i0])) * 1e4 if ws - 300 - i0 >= 0 else float("nan")
        rows.append({
            "day": day, "slug": slug, "ws": ws, "pnl": w.net_settlement_pnl, "fills": len(w.fills),
            "contracts": sum(f.qty for f in w.fills), "peak_q": w.peak_abs_q,
            "rt": getattr(a, "round_trip_pnl", None), "lo": getattr(a, "leftover_pnl", None),
            "exit_fees": w.exit_fees_usd,
            "hour_et": (datetime.fromtimestamp(ws, UTC) - timedelta(hours=5)).hour,
            "vol5_pre": lvol(arr, i0, ws - 300, ws), "vol30_pre": lvol(arr, i0, ws - 1800, ws),
            "prev_move_bp": prev_move,
            "prev_prints": prev["prints"] if prev else float("nan"),
            "prints": len(fl),
            "spread20": (ba - bb) if bb is not None and ba is not None else float("nan"),
            "absm20": abs(mid - 0.5),
            "vol_in": lvol(arr, i0, ws, we),
            "end_dist_bp": abs(np.log(ix_end / k)) * 1e4 if k else float("nan"),
        })
        prev = {"prints": len(fl)}
    return rows


def summarize(df: pl.DataFrame) -> None:
    t = df.filter(pl.col("fills") > 0)
    print(f"windows {len(df)}, traded {len(t)}; win% (traded) {100 * (t['pnl'] > 0).mean():.1f}, "
          f"mean {100 * t['pnl'].mean():+.2f}c, win% all windows (pnl>0) {100 * (df['pnl'] > 0).mean():.1f}")
    for d in DAYS:
        x = t.filter(pl.col("day") == d)
        print(f"  {d}: traded {len(x)} win% {100 * (x['pnl'] > 0).mean():.1f} mean {100 * x['pnl'].mean():+.2f}c "
              f"rt {100 * x['rt'].mean():+.2f}c lo {100 * x['lo'].mean():+.2f}c")
    feats = ["vol5_pre", "vol30_pre", "prev_move_bp", "prev_prints", "spread20", "absm20", "hour_et", "vol_in", "end_dist_bp", "prints"]
    print("\nwin% / mean c by tercile (cut on Dec 7), traded windows: Dec 6 | Dec 7 | Dec 8")
    for f in feats:
        e = t.filter((pl.col("day") == "2026-12-07") & pl.col(f).is_not_nan())
        if len(e) < 30:
            continue
        q1, q2 = np.nanpercentile(e[f].to_numpy(), [33.3, 66.7])
        line = f"  {f:>13} cuts {q1:.3g}/{q2:.3g}:"
        for d in DAYS:
            x = t.filter((pl.col("day") == d) & pl.col(f).is_not_nan())
            parts = []
            for lo, hi in ((-np.inf, q1), (q1, q2), (q2, np.inf)):
                y = x.filter((pl.col(f) > lo) & (pl.col(f) <= hi))
                parts.append(f"{100 * (y['pnl'] > 0).mean():3.0f}%/{100 * y['pnl'].mean():+5.1f}" if len(y) else "  -  ")
            line += "  " + " ".join(parts) + " |"
        print(line)


if __name__ == "__main__":
    with ProcessPoolExecutor(3) as ex:
        rows = [r for rs in ex.map(day_rows, DAYS) for r in rs]
    df = pl.DataFrame(rows)
    df.write_parquet("reports/window_features_20261209.parquet")
    summarize(df)
