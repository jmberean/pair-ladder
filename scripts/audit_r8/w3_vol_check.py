"""W3.2: Live volatility estimate, EWMA vs HAR-5s vs market implied vol & HAR seeding.

Checks:
  1. Live runs (decisions_*.jsonl): run durations, sigma_bp distributions, whether
     HAR-5s (HAR_WARMUP_S = 1800) ever warmed up in any live run.
  2. Out-of-sample Dec 6-8 volatility evaluation on brti_proxy_ws (1s whole-second prints):
     EWMA-5s (hl=300s) vs HAR5_300S_FIT (from strategy/live/index_feed.py) vs realized 5s RV
     and realized 5m settlement-average variance (avg_open, QLIKE & bias).
  3. Market implied sigma (inverting discrete-grid probit on clean recorded BTC-5m windows
     for |mid - 0.5| in [0.15, 0.40]) vs EWMA-5s and HAR5-5s.
  4. HAR-5s startup seeding simulation from brti_proxy_ws on disk (handling gaps like the
     Dec 8 overnight 06-14 UTC sleep).
"""

from __future__ import annotations

import glob
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import polars as pl
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analytics.tape import load_tape  # noqa: E402
from census.stats import cluster_t_ratio  # noqa: E402
from model.discrete import Grid, moments  # noqa: E402
from model.volatility import (  # noqa: E402
    averaged_window_var_factor,
    ewma_variance,
    har_features,
    predict_har,
    qlike_canonical,
    qlike_excess,
)
from strategy.live.index_feed import HAR5_300S_FIT, HAR_WARMUP_S  # noqa: E402


def check_live_runs() -> None:
    print("=== 1. LIVE RUNS VOLATILITY SUMMARY (decisions_*.jsonl) ===")
    by_run: dict[str, list[tuple[float, float | None, str]]] = defaultdict(list)
    for path in sorted(glob.glob("data/live_us/live/decisions_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "decision":
                    by_run[r["run"]].append((r["t"], r.get("sigma_bp"), r.get("slug", "")))

    for run_id in sorted(by_run):
        recs = sorted(by_run[run_id], key=lambda x: x[0])
        dur_s = recs[-1][0] - recs[0][0]
        sigs = np.array([x[1] for x in recs if x[1] is not None], dtype=float)
        har_possible = dur_s >= HAR_WARMUP_S
        if sigs.size:
            print(
                f"  {run_id}: dur={dur_s/60:5.1f}m har_warm={str(har_possible):5s} n_sig={sigs.size:4d} "
                f"sigma_bp p10={np.percentile(sigs,10):.3f} p50={np.median(sigs):.3f} "
                f"p90={np.percentile(sigs,90):.3f} min={sigs.min():.3f} max={sigs.max():.3f}"
            )
        else:
            print(f"  {run_id}: dur={dur_s/60:5.1f}m har_warm={str(har_possible):5s} n_sig=0")


def load_proxy_1s(root: str = "data/index/btc-usd/brti_proxy_ws/**/*.parquet") -> tuple[np.ndarray, np.ndarray]:
    """Load all 1s whole-second prints from brti_proxy_ws (calc_ms % 1000 == 0)."""
    files = sorted(glob.glob(root, recursive=True))
    df = (
        pl.scan_parquet(files)
        .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
        .select((pl.col("calc_ms") // 1000).alias("s"), "value")
        .unique("s")
        .sort("s")
        .collect()
    )
    return df["s"].to_numpy().astype(np.int64), df["value"].to_numpy().astype(float)


def eval_proxy_vol() -> None:
    print("\n=== 2. OUT-OF-SAMPLE DEC 6-8 VOLATILITY ON brti_proxy_ws ===")
    s_all, v_all = load_proxy_1s()
    # Focus on Dec 6 22:09 onward (t >= 1796594979)
    mask = s_all >= 1796590000
    s_sub, v_sub = s_all[mask], v_all[mask]
    # Split into contiguous segments (gap <= 10s; small <=5s gaps forward-filled for 5s grid)
    diffs = np.diff(s_sub)
    breaks = np.flatnonzero(diffs > 10)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks + 1, [s_sub.size]))
    print(f"Segments on Dec 6-8 (gap <= 10s): {len(starts)}")
    for st, en in zip(starts, ends):
        if en - st >= 300:
            print(f"  seg [{s_sub[st]} .. {s_sub[en-1]}] len={en-st}s ({(s_sub[en-1]-s_sub[st])/3600:.2f}h)")

    # Build contiguous 1s grid per segment >= 22000s (or >= 3600s for EWMA) and score 5m windows
    c_open = averaged_window_var_factor(300, 60, conditional_at_open=True)
    win_rows = []
    for st, en in zip(starts, ends):
        t_seg = s_sub[st:en]
        v_seg = v_sub[st:en]
        if t_seg[-1] - t_seg[0] < 3600:
            continue
        t0 = int(t_seg[0])
        t1 = int(t_seg[-1])
        grid_t = np.arange(t0, t1 + 1, dtype=np.int64)
        p_map = dict(zip(t_seg.tolist(), v_seg.tolist(), strict=True))
        x = np.array([p_map.get(int(t), np.nan) for t in grid_t], dtype=float)
        # Forward-fill tiny <=10s missing ticks
        idx = np.where(np.isnan(x), 0, np.arange(x.size))
        np.maximum.accumulate(idx, out=idx)
        x = x[idx]
        # 60-print rolling average A[t] = mean(x[t-59..t])
        cs = np.concatenate(([0.0], np.cumsum(x)))
        avg60 = np.full(x.size, np.nan)
        avg60[59:] = (cs[60:] - cs[:-60]) / 60.0

        v_ewma = ewma_variance(x, ret_s=5, halflife_s=300.0)
        rv_mat = har_features(x, ret_s=5, windows_s=HAR5_300S_FIT.windows_s)
        v_har = predict_har(rv_mat, HAR5_300S_FIT)

        # Cold-start EWMA (only 15m = 900s warmup) vs warmed EWMA
        # Evaluate on 300s boundary windows where both v_ewma and v_har are finite
        first_w = ((t0 + 21600) // 300 + 1) * 300
        for wt in range(first_w, t1 - 300 + 1, 300):
            j_open = wt - 1 - t0
            j_close = wt + 299 - t0
            if j_open < 0 or j_close >= x.size:
                continue
            if not (np.isfinite(v_ewma[j_open]) and np.isfinite(v_har[j_open]) and np.isfinite(avg60[j_close])):
                continue
            # Realized avg_open variance
            y_open = (((avg60[j_close] - x[j_open]) / x[j_open]) ** 2) / c_open
            # Realized 5s RV over [wt-1 .. wt+299]
            seg_px = x[j_open : j_close + 1]
            r5 = np.log(seg_px[5::5] / seg_px[:-5:5])
            rv5 = float(np.mean(r5 * r5) / 5.0)
            win_rows.append((wt, float(v_ewma[j_open]), float(v_har[j_open]), float(y_open), rv5))

    if not win_rows:
        print("  No 5m windows with >=6h contiguous history!")
        return

    arr = np.array(win_rows)
    v_ew, v_ha, y_op, rv5 = arr[:, 1], arr[:, 2], arr[:, 3], arr[:, 4]
    sig_ew = np.sqrt(v_ew) * 1e4
    sig_ha = np.sqrt(v_ha) * 1e4
    sig_rv5 = np.sqrt(rv5) * 1e4

    print(f"Evaluated 5m windows (with >=6h history): n={len(arr)}")
    print(
        f"  Mean sigma (bp/s^0.5): EWMA={sig_ew.mean():.3f} HAR5={sig_ha.mean():.3f} RV5={sig_rv5.mean():.3f}"
    )
    print(
        f"  Mean var (bp^2/s):     EWMA={(v_ew*1e8).mean():.3f} HAR5={(v_ha*1e8).mean():.3f} "
        f"RV5={(rv5*1e8).mean():.3f} y_open={(y_op*1e8).mean():.3f}"
    )
    # Cluster-t CI on log(sig_ew / sig_rv5) and var ratio and QLIKE diff
    r_sig, lo_s, hi_s, _ = cluster_t_ratio(sig_ew - sig_rv5, np.ones(len(arr)))
    q_ew_op = qlike_excess(v_ew, y_op)
    q_ha_op = qlike_excess(v_ha, y_op)
    dq_op, lo_qop, hi_qop, _ = cluster_t_ratio(q_ew_op - q_ha_op, np.ones(len(arr)))
    q_ew_rv = qlike_excess(v_ew, rv5)
    q_ha_rv = qlike_excess(v_ha, rv5)
    dq_rv, lo_qrv, hi_qrv, _ = cluster_t_ratio(q_ew_rv - q_ha_rv, np.ones(len(arr)))
    print(f"  (sigma_ewma - sigma_rv5) bp: {r_sig:+.3f} [{lo_s:+.3f}, {hi_s:+.3f}]")
    print(
        f"  avg_open excess QLIKE: EWMA={q_ew_op.mean():.4f} HAR5={q_ha_op.mean():.4f} "
        f"diff(EW-HAR)={dq_op:+.4f} [{lo_qop:+.4f}, {hi_qop:+.4f}] ({100*dq_op/q_ew_op.mean():+.1f}%)"
    )
    print(
        f"  rv_5s excess QLIKE:    EWMA={q_ew_rv.mean():.4f} HAR5={q_ha_rv.mean():.4f} "
        f"diff(EW-HAR)={dq_rv:+.4f} [{lo_qrv:+.4f}, {hi_qrv:+.4f}] ({100*dq_rv/q_ew_rv.mean():+.1f}%)"
    )


def eval_implied_vol() -> None:
    print("\n=== 3. MARKET IMPLIED SIGMA vs EWMA & HAR5 ON CLEAN TAPE ===")
    tape = load_tape("data", "btc-5m", with_model=True)
    s_all, v_all = load_proxy_1s()
    p_map = dict(zip(s_all.tolist(), v_all.tolist(), strict=True))

    # Precompute HAR5 and EWMA-5s on contiguous proxy segments
    diffs = np.diff(s_all)
    breaks = np.flatnonzero(diffs > 10)
    starts = np.concatenate(([0], breaks + 1))
    ends = np.concatenate((breaks + 1, [s_all.size]))
    har_map: dict[int, float] = {}
    ewma_map: dict[int, float] = {}
    for st, en in zip(starts, ends):
        t_seg = s_all[st:en]
        v_seg = v_all[st:en]
        if t_seg[-1] - t_seg[0] < 900:
            continue
        t0, t1 = int(t_seg[0]), int(t_seg[-1])
        grid_t = np.arange(t0, t1 + 1, dtype=np.int64)
        pm = dict(zip(t_seg.tolist(), v_seg.tolist(), strict=True))
        x = np.array([pm.get(int(t), np.nan) for t in grid_t], dtype=float)
        idx = np.where(np.isnan(x), 0, np.arange(x.size))
        np.maximum.accumulate(idx, out=idx)
        x = x[idx]
        v_ew = ewma_variance(x, ret_s=5, halflife_s=300.0)
        for j, t in enumerate(grid_t):
            if np.isfinite(v_ew[j]):
                ewma_map[int(t)] = math.sqrt(float(v_ew[j])) * 1e4
        if t1 - t0 >= HAR_WARMUP_S:
            # Allow HAR with >= 1800s warmup (missing 6h window uses available span? wait: har_features requires 21600s!)
            rv_mat = har_features(x, ret_s=5, windows_s=HAR5_300S_FIT.windows_s)
            v_ha = predict_har(rv_mat, HAR5_300S_FIT)
            for j, t in enumerate(grid_t):
                if np.isfinite(v_ha[j]):
                    har_map[int(t)] = math.sqrt(float(v_ha[j])) * 1e4

    win_diffs = []
    win_ratios = []
    win_har_diffs = []
    n_obs_ew = 0
    n_obs_har = 0
    for w in tape.windows:
        s = w.grid_s
        mid_s = w.mid.asof(s * 1000.0, max_age_ms=2000.0)
        i_hat_s = tape.nowcast.asof(s * 1000.0, max_age_ms=2000.0)
        ew_vals, imp_vals, har_vals, imp_h_vals = [], [], [], []
        for j, sec in enumerate(s):
            tl = w.end - int(sec)
            if tl < 30 or tl > 280:
                continue
            m = float(mid_s[j])
            ih = float(i_hat_s[j])
            if not (np.isfinite(m) and np.isfinite(ih)):
                continue
            # Restrict to |mid - 0.5| in [0.15, 0.40] so |z_mkt| in [0.385, 1.282]
            if not (0.15 <= abs(m - 0.5) <= 0.40):
                continue
            z_mkt = float(norm.ppf(m))
            # Check model expected D and unit variance
            try:
                mom = moments(
                    now=float(sec),
                    close=Grid(last=float(w.end - 1)),
                    open_=None,
                    k=w.k,
                    prints=lambda t, _s=int(sec): p_map.get(int(round(t))) if int(round(t)) <= _s else None,
                    i_hat=ih,
                    sigma=1.0,
                    s_e=0.0,
                )
            except ValueError:
                continue
            if mom.var <= 0 or mom.mean * z_mkt <= 0:
                continue
            # Total sd implied by market = mom.mean / z_mkt; subtract (w_f * s_e)^2 with s_e=0.7bp
            sd_tot = mom.mean / z_mkt
            se_usd = 0.7 * 1e-4 * ih
            var_diff = sd_tot * sd_tot - (mom.w_future * se_usd) ** 2
            if var_diff <= 0:
                continue
            sig_imp_bp = 1e4 * math.sqrt(var_diff / mom.var)
            if not (0.2 <= sig_imp_bp <= 10.0):
                continue
            sig_ew = ewma_map.get(int(sec) - 1)
            if sig_ew is not None:
                ew_vals.append(sig_ew)
                imp_vals.append(sig_imp_bp)
            sig_ha = har_map.get(int(sec) - 1)
            if sig_ha is not None:
                har_vals.append(sig_ha)
                imp_h_vals.append(sig_imp_bp)

        if ew_vals:
            ew_a, imp_a = np.array(ew_vals), np.array(imp_vals)
            win_diffs.append((w.slug, float(np.mean(ew_a - imp_a)), float(np.mean(imp_a)), float(np.mean(ew_a))))
            win_ratios.append((w.slug, float(np.sum(ew_a)), float(np.sum(imp_a))))
            n_obs_ew += len(ew_vals)
        if har_vals:
            ha_a, imp_ha = np.array(har_vals), np.array(imp_h_vals)
            win_har_diffs.append((w.slug, float(np.mean(ha_a - imp_ha)), float(np.mean(imp_ha)), float(np.mean(ha_a))))
            n_obs_har += len(har_vals)

    if win_diffs:
        d_ew = np.array([x[1] for x in win_diffs])
        imp_m = np.array([x[2] for x in win_diffs])
        ew_m = np.array([x[3] for x in win_diffs])
        bias, lo, hi, _ = cluster_t_ratio(d_ew, np.ones(len(d_ew)))
        rat, lo_r, hi_r, _ = cluster_t_ratio([x[1] for x in win_ratios], [x[2] for x in win_ratios])
        print(f"EWMA-5s vs Market Implied sigma (win={len(win_diffs)}, obs={n_obs_ew}):")
        print(f"  mean sig_ewma={ew_m.mean():.3f} bp, mean sig_implied={imp_m.mean():.3f} bp")
        print(f"  bias (ewma - implied): {bias:+.3f} [{lo:+.3f}, {hi:+.3f}] bp")
        print(f"  ratio (ewma / implied): {rat:.3f} [{lo_r:.3f}, {hi_r:.3f}]")
    if win_har_diffs:
        d_ha = np.array([x[1] for x in win_har_diffs])
        imp_hm = np.array([x[2] for x in win_har_diffs])
        ha_m = np.array([x[3] for x in win_har_diffs])
        bias_h, lo_h, hi_h, _ = cluster_t_ratio(d_ha, np.ones(len(d_ha)))
        print(f"HAR5 vs Market Implied sigma (win={len(win_har_diffs)}, obs={n_obs_har}):")
        print(f"  mean sig_har5={ha_m.mean():.3f} bp, mean sig_implied={imp_hm.mean():.3f} bp")
        print(f"  bias (har5 - implied): {bias_h:+.3f} [{lo_h:+.3f}, {hi_h:+.3f}] bp")


def check_har_seeding() -> None:
    """Inspect brti_proxy_ws gaps on Dec 7-8 and verify causal HAR-5s seeding."""
    print("\n=== 4. HAR-5s STARTUP SEEDING CHECK ON brti_proxy_ws (Dec 7-8) ===")
    s_all, v_all = load_proxy_1s()
    # Check coverage before each Dec 7-8 live run start time
    for m in sorted(glob.glob("data/live_us/live/manifest_*.json")):
        d = json.loads(Path(m).read_text())
        run_id = d["run_id"]
        # Parse run start UTC from run_id e.g. 20261208T150030Z-85164
        # Better: first decision or event timestamp
        evs = []
        date_str = f"{run_id[:4]}-{run_id[4:6]}-{run_id[6:8]}"
        ev_file = Path(f"data/live_us/live/events_{date_str}.jsonl")
        if ev_file.exists():
            with ev_file.open() as f:
                for line in f:
                    r = json.loads(line)
                    if r.get("run") == run_id:
                        evs.append(r["t"])
                        break
        if not evs:
            continue
        t_start = int(evs[0])
        # How many 1s prints exist in [t_start - 21600, t_start) and [t_start - 1800, t_start)?
        w6h = s_all[(s_all >= t_start - 21600) & (s_all < t_start)]
        w30m = s_all[(s_all >= t_start - 1800) & (s_all < t_start)]
        w5m = s_all[(s_all >= t_start - 300) & (s_all < t_start)]
        max_gap_6h = int(np.diff(w6h).max()) if w6h.size > 1 else -1

        # Simulate seeding a fresh IndexFeed with prints in [t_start - 21660, t_start)
        import tempfile
        from recorder.store import Store
        from strategy.live.index_feed import IndexFeed
        min_cfg = {
            "http": {"user_agent": "audit/1.0"},
            "brti": {
                "deviation_from_mid": 0.005, "potentially_erroneous": 0.05,
                "retrieval_lag_s": 10.0, "lambda_factor": 0.3, "target_levels": 100,
                "cap_window": 0.05, "cap_min_levels": 50, "cap_sigmas": 5.0,
                "trim_frac": 0.01, "precision": 0.01, "keep_within": 0.05,
                "exchanges": {},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            feed = IndexFeed(min_cfg, Store(Path(td), "audit", venue="index"), vol_model="har5", use_kalman_nowcast=False)
            idx_hist = np.flatnonzero((s_all >= t_start - 21660) & (s_all < t_start))
            for idx_i in idx_hist:
                feed.on_print(int(s_all[idx_i]), float(v_all[idx_i]))
            sig_seeded = feed.sigma(0.3, 20.0) * 1e4
            print(
                f"  {run_id} (t0={t_start}): 30m={w30m.size:4d}/1800, 6h={w6h.size:5d}/21600 "
                f"(max_gap_6h={max_gap_6h:5d}s), 5m={w5m.size:3d}/300 | "
                f"seeded har_active={str(feed.har_active):5s} n_ret={feed.n_ret:5d} sig_bp={sig_seeded:.3f}"
            )


if __name__ == "__main__":
    check_live_runs()
    eval_proxy_vol()
    eval_implied_vol()
    check_har_seeding()
