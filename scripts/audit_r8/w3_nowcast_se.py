"""W3.3: Nowcast composite S(t) and Kalman s_e residual audit.

Evaluates:
  1. Live s_e_bp and |e| residuals in data/live_us/live/decisions_*.jsonl.
  2. Per-exchange mid residuals vs brti_proxy_ws (1s) on Dec 6-8 (excluding gap hours).
  3. Strictly causal composite S(t-) alternatives on brti_nowcast_ws (latest tick <= s*1000)
     against brti_proxy_ws (1s):
       - median (current live StreamRecorder.nowcast)
       - mean, trimmed-1 mean (drop min/max), trimmed-2 mean
       - subset medians/means (e.g. core 4/5 exchanges)
       - walk-forward causal ridge linear combination of exchange mids
     All fed through model/nowcast.py:evaluate_nowcast (Kalman filter).
  4. On brti_books_ws (60s snapshots of full 7-exchange books): test spread-weighted,
     depth-weighted, and top-N-level micro-VWAP / fast-proxy composites vs brti_proxy_ws
     (strictly causal against the 1s print).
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

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model.nowcast import NowcastParams, evaluate_nowcast  # noqa: E402

EXCHANGES = ("coinbase", "kraken", "bitstamp", "gemini", "cryptocom", "bullish", "lmax")


def _read_concat(files: list[str], cols: list[str], min_ms: int) -> pl.DataFrame:
    dfs = []
    for f in files:
        df = pl.read_parquet(f)
        if df.is_empty() or df["calc_ms"].max() < min_ms:
            continue
        present = [c for c in cols if c in df.columns]
        sub = df.select(present).filter(pl.col("calc_ms") >= min_ms)
        if not sub.is_empty():
            dfs.append(sub)
    return pl.concat(dfs, how="diagonal_relaxed") if dfs else pl.DataFrame()


def check_live_se() -> None:
    print("=== 1. LIVE s_e_bp IN decisions_*.jsonl ===")
    by_run = defaultdict(list)
    all_se = []
    for path in sorted(glob.glob("data/live_us/live/decisions_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") != "decision":
                    continue
                se = r.get("s_e_bp")
                if se is not None:
                    by_run[r["run"]].append(float(se))
                    all_se.append(float(se))
    arr = np.array(all_se)
    print(
        f"All live decisions with s_e_bp: n={arr.size} across {len(by_run)} runs | "
        f"p10={np.percentile(arr,10):.3f} p50={np.median(arr):.3f} p95={np.percentile(arr,95):.3f} "
        f"breach(>=0.5bp)={100*np.mean(arr>=0.5):.1f}%"
    )
    for run_id in sorted(by_run):
        a = np.array(by_run[run_id])
        print(
            f"  {run_id}: n={a.size:4d} p50={np.median(a):.3f} p95={np.percentile(a,95):.3f} "
            f"breach={100*np.mean(a>=0.5):.1f}%"
        )


def load_aligned_nowcast_proxy(root_dir: str = "data/index/btc-usd", min_s: int = 1796594979):
    """Align each 1s brti_proxy_ws print with the latest brti_nowcast_ws tick <= s*1000."""
    px_files = sorted(glob.glob(f"{root_dir}/brti_proxy_ws/**/*.parquet", recursive=True))
    nc_files = sorted(glob.glob(f"{root_dir}/brti_nowcast_ws/**/*.parquet", recursive=True))
    px_cols = ["calc_ms", "value", "raw"] + [f"{ex}_mid" for ex in EXCHANGES] + [f"{ex}_age_ms" for ex in EXCHANGES]
    nc_cols = ["calc_ms", "nowcast", "n"] + [f"{ex}_mid" for ex in EXCHANGES]
    px = (
        _read_concat(px_files, px_cols, min_s * 1000)
        .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
        .unique("calc_ms")
        .sort("calc_ms")
    )
    nc = (
        _read_concat(nc_files, nc_cols, min_s * 1000)
        .filter(pl.col("nowcast").is_not_null())
        .rename({"calc_ms": "nc_ms", **{f"{ex}_mid": f"nc_{ex}" for ex in EXCHANGES}})
        .unique("nc_ms")
        .sort("nc_ms")
    )
    joined = px.join_asof(nc, left_on="calc_ms", right_on="nc_ms", strategy="backward", tolerance=2000)
    joined = joined.filter(pl.col("nowcast").is_not_null())
    return joined


def eval_composite(name: str, ts_s: np.ndarray, idx: np.ndarray, spot: np.ndarray) -> None:
    ok = np.isfinite(ts_s) & np.isfinite(idx) & np.isfinite(spot) & (spot > 0)
    res = evaluate_nowcast(ts_s[ok], idx[ok], spot[ok], params=NowcastParams(calibrated=True), warmup=60)
    c = res.calibrated
    u = res.uncalibrated
    print(
        f"  {name:26s} (n={c.n:5d}): raw_sd={res.raw_spot.sd_bp:.3f} uncal_sd={u.sd_bp:.3f} | "
        f"cal_sd={c.sd_bp:.3f} p95|e|={c.p95_abs_bp:.3f} s_e_p50={c.s_e_median_bp:.3f} "
        f"s_e_p95={c.s_e_p95_bp:.3f} ks3_se>0.5={c.ks3_se_breach_pct:5.1f}% cancel>2bp={c.ks3_cancel_all_pct:.2f}%"
    )


def analyze_nowcast_composites() -> None:
    print("\n=== 2. PER-EXCHANGE RESIDUALS & CAUSAL COMPOSITES (Dec 6-8 btc-usd) ===")
    df_all = load_aligned_nowcast_proxy("data/index/btc-usd", min_s=1796594979)
    # Filter to healthy periods where >= 6 of 7 exchanges are fresh (excludes Mac sleep/gap startups)
    df = df_all.filter(pl.col("n") >= 6)
    print(f"Aligned 1s prints with causal 20ms nowcast (<=2s): total={df_all.height}, healthy(n>=6)={df.height}")
    lag_ms = (df["calc_ms"] - df["nc_ms"]).to_numpy()
    print(f"Nowcast age before whole second (ms): p50={np.median(lag_ms):.1f}, p95={np.percentile(lag_ms, 95):.1f}")

    idx = df["value"].to_numpy().astype(float)
    ts_s = (df["calc_ms"] // 1000).to_numpy().astype(float)

    print("\nPer-exchange mid vs brti_proxy_ws.value (at causal nowcast time nc_ms, n>=6):")
    for ex in EXCHANGES:
        m = df[f"nc_{ex}"].to_numpy().astype(float)
        ok = np.isfinite(m)
        err_bp = (idx[ok] - m[ok]) / idx[ok] * 1e4
        age = df[f"{ex}_age_ms"].to_numpy().astype(float)
        age_ok = age[np.isfinite(age)]
        print(
            f"  {ex:10s}: n={ok.sum():5d}/{df.height} bias={err_bp.mean():+.3f} bp "
            f"sd={err_bp.std(ddof=1):.3f} bp p95|e|={np.percentile(np.abs(err_bp), 95):.3f} bp "
            f"(proxy age_ms p50={np.median(age_ok):.0f} p95={np.percentile(age_ok,95):.0f})"
        )

    M = np.column_stack([df[f"nc_{ex}"].to_numpy().astype(float) for ex in EXCHANGES])
    print("\nCausal Kalman evaluation of alternative composites S(t-) (n>=6):")
    eval_composite("live_median_all7", ts_s, idx, df["nowcast"].to_numpy().astype(float))
    eval_composite("mean_all7", ts_s, idx, np.nanmean(M, axis=1))

    def trimmed_mean(mat: np.ndarray, k_trim: int) -> np.ndarray:
        out = np.full(mat.shape[0], np.nan)
        for i in range(mat.shape[0]):
            row = np.sort(mat[i][np.isfinite(mat[i])])
            if row.size >= 2 * k_trim + 1:
                out[i] = float(row[k_trim:-k_trim].mean())
            elif row.size > 0:
                out[i] = float(np.median(row))
        return out

    eval_composite("trimmed1_mean", ts_s, idx, trimmed_mean(M, 1))
    eval_composite("trimmed2_mean", ts_s, idx, trimmed_mean(M, 2))

    for label, keep in [
        ("median_no_lmax", [0, 1, 2, 3, 4, 5]),
        ("mean_no_lmax", [0, 1, 2, 3, 4, 5]),
        ("median_no_lmax_gem", [0, 1, 2, 4, 5]),
        ("mean_no_lmax_gem", [0, 1, 2, 4, 5]),
        ("median_no_lmax_crypto", [0, 1, 2, 3, 5]),
        ("mean_no_lmax_crypto", [0, 1, 2, 3, 5]),
        ("mean_cb_kr_bs_gem", [0, 1, 2, 3]),
        ("mean_cb_kr_crypto", [0, 1, 4]),
        ("coinbase_only", [0]),
    ]:
        sub = M[:, keep]
        has_any = np.any(np.isfinite(sub), axis=1)
        s_vec = np.full(sub.shape[0], np.nan)
        if label.startswith("median"):
            s_vec[has_any] = np.nanmedian(sub[has_any], axis=1)
        else:
            s_vec[has_any] = np.nanmean(sub[has_any], axis=1)
        eval_composite(label, ts_s, idx, s_vec)

    # Walk-forward causal OLS/Ridge on relative differences (using first half -> second half)
    all7 = np.all(np.isfinite(M), axis=1)
    M7 = M[all7]
    idx7 = idx[all7]
    ts7 = ts_s[all7]
    split = len(idx7) // 2
    X_tr = (M7[:split, 1:] - M7[:split, 0:1]) / M7[:split, 0:1]
    y_tr = (idx7[:split] - M7[:split, 0]) / M7[:split, 0]
    X1 = np.column_stack([np.ones(X_tr.shape[0]), X_tr])
    # Tiny ridge relative to X_tr^T X_tr (~1e-8 * N)
    lam = 1e-10 * X1.shape[0]
    reg = np.eye(X1.shape[1])
    reg[0, 0] = 0.0
    coef = np.linalg.solve(X1.T @ X1 + lam * reg, X1.T @ y_tr)
    w_rest = coef[1:]
    w_all = np.concatenate(([1.0 - w_rest.sum()], w_rest))
    print("\nWalk-forward train-half OLS weights (sum=1):")
    for ex, wt in zip(EXCHANGES, w_all):
        print(f"  {ex:10s}: {wt:+.3f}")
    s_oos = M7[split:] @ w_all
    print("Out-of-sample second half comparison:")
    eval_composite("oos_median_all7", ts7[split:], idx7[split:], np.median(M7[split:], axis=1))
    eval_composite("oos_trimmed1_mean", ts7[split:], idx7[split:], trimmed_mean(M7[split:], 1))
    eval_composite("oos_mean_no_lmax_gem", ts7[split:], idx7[split:], np.mean(M7[split:, [0, 1, 2, 4, 5]], axis=1))
    # Simple non-negative core-4 weighted composite (0.40 CB + 0.35 Crypto + 0.15 Bullish + 0.10 Kraken, renormalized)
    def core4_weighted(mat: np.ndarray) -> np.ndarray:
        w = np.array([0.40, 0.10, 0.0, 0.0, 0.35, 0.15, 0.0])
        ok_m = np.isfinite(mat)
        num = np.nansum(mat * w[None, :], axis=1)
        den = np.sum(ok_m * w[None, :], axis=1)
        out = np.full(mat.shape[0], np.nan)
        ok = den > 0
        out[ok] = num[ok] / den[ok]
        return out

    eval_composite("core4_weighted", ts_s, idx, core4_weighted(M))
    eval_composite("oos_core4_weighted", ts7[split:], idx7[split:], core4_weighted(M7[split:]))
    eval_composite("oos_ols_7ex", ts7[split:], idx7[split:], s_oos)
    # Also test btc-usd-live (exact live recording)
    df_live = load_aligned_nowcast_proxy("data/index/btc-usd-live", min_s=1796594979).filter(pl.col("n") >= 6)
    if not df_live.is_empty():
        print(f"\nLive stream cross-check (data/index/btc-usd-live, n={df_live.height}):")
        Ml = np.column_stack([df_live[f"nc_{ex}"].to_numpy().astype(float) for ex in EXCHANGES])
        il = df_live["value"].to_numpy().astype(float)
        tl = (df_live["calc_ms"] // 1000).to_numpy().astype(float)
        eval_composite("live_stream_median", tl, il, df_live["nowcast"].to_numpy().astype(float))
        eval_composite("live_stream_trim1", tl, il, trimmed_mean(Ml, 1))
        eval_composite("live_stream_no_lmax_gem", tl, il, np.nanmean(Ml[:, [0, 1, 2, 4, 5]], axis=1))
        eval_composite("live_stream_core4_wt", tl, il, core4_weighted(Ml))
        eval_composite("live_stream_ols_from_res", tl, il, np.where(np.all(np.isfinite(Ml), axis=1), Ml @ w_all, np.nan))


def analyze_books_ws() -> None:
    """Test depth-weighted / spread-weighted composites on 60s brti_books_ws snapshots."""
    print("\n=== 3. DEPTH/SPREAD COMPOSITES ON brti_books_ws (60s snapshots, Dec 6-8) ===")
    bk_files = sorted(glob.glob("data/index/btc-usd/brti_books_ws/**/*.parquet", recursive=True))
    px_files = sorted(glob.glob("data/index/btc-usd/brti_proxy_ws/**/*.parquet", recursive=True))
    bk = _read_concat(bk_files, ["calc_ms", "exchange", "bid_px", "bid_sz", "ask_px", "ask_sz"], 1796594979 * 1000)
    px = (
        _read_concat(px_files, ["calc_ms", "value", "raw"], 1796594979 * 1000)
        .filter((pl.col("calc_ms") % 60000 == 0) & pl.col("value").is_not_null())
        .unique("calc_ms")
        .sort("calc_ms")
    )
    px_map = dict(zip(px["calc_ms"].to_numpy().tolist(), px["value"].to_numpy().tolist(), strict=True))

    by_ts = defaultdict(dict)
    for row in bk.iter_rows(named=True):
        cm = row["calc_ms"]
        if cm in px_map:
            by_ts[cm][row["exchange"]] = row

    errs = defaultdict(list)
    for cm, ex_map in sorted(by_ts.items()):
        if len(ex_map) < 6:
            continue
        val = px_map[cm]
        mids = {}
        inv_spr_w = {}
        depth_w = {}
        vwap_1btc = {}
        for ex, r in ex_map.items():
            bp, bs = r["bid_px"], r["bid_sz"]
            ap, asz = r["ask_px"], r["ask_sz"]
            if not bp or not ap:
                continue
            bb, ba = bp[0], ap[0]
            if ba <= bb:
                continue
            mid = 0.5 * (bb + ba)
            spr_bp = max((ba - bb) / mid * 1e4, 0.05)
            # Depth within 10 bp of mid
            db = sum(sz for p, sz in zip(bp, bs) if p >= mid * (1 - 10e-4))
            da = sum(sz for p, sz in zip(ap, asz) if p <= mid * (1 + 10e-4))
            dep = max(min(db, da), 0.0)
            mids[ex] = mid
            inv_spr_w[ex] = 1.0 / (spr_bp * spr_bp)
            depth_w[ex] = dep

            # 1 BTC impact mid per exchange
            def impact_px(pxs, szs, target=1.0):
                rem = target
                cost = 0.0
                for p, s in zip(pxs, szs):
                    take = min(rem, s)
                    cost += take * p
                    rem -= take
                    if rem <= 1e-9:
                        return cost / target
                return None

            ib = impact_px(bp, bs, 1.0)
            ia = impact_px(ap, asz, 1.0)
            if ib is not None and ia is not None:
                vwap_1btc[ex] = 0.5 * (ib + ia)

        if len(mids) < 3:
            continue
        arr_m = np.sort(list(mids.values()))
        errs["median"].append((val - float(np.median(arr_m))) / val * 1e4)
        errs["mean"].append((val - float(np.mean(arr_m))) / val * 1e4)
        if len(arr_m) >= 3:
            errs["trim1"].append((val - float(arr_m[1:-1].mean())) / val * 1e4)
        sw = sum(inv_spr_w.values())
        if sw > 0:
            s_spr = sum(mids[e] * inv_spr_w[e] for e in mids) / sw
            errs["inv_spread2"].append((val - s_spr) / val * 1e4)
        dw = sum(depth_w.values())
        if dw > 0:
            s_dep = sum(mids[e] * depth_w[e] for e in mids) / dw
            errs["depth_10bp"].append((val - s_dep) / val * 1e4)
            # Sqrt-depth weighted
            sdw = sum(math.sqrt(depth_w[e]) for e in mids)
            s_sdep = sum(mids[e] * math.sqrt(depth_w[e]) for e in mids) / sdw
            errs["sqrt_depth_10bp"].append((val - s_sdep) / val * 1e4)
        if vwap_1btc:
            errs["median_1btc_mid"].append((val - float(np.median(list(vwap_1btc.values())))) / val * 1e4)
            errs["mean_1btc_mid"].append((val - float(np.mean(list(vwap_1btc.values())))) / val * 1e4)
            cw = {"coinbase": 0.40, "cryptocom": 0.35, "bullish": 0.15, "kraken": 0.10}
            c_den = sum(cw[e] for e in cw if e in vwap_1btc)
            if c_den > 0:
                s_c1 = sum(cw[e] * vwap_1btc[e] for e in cw if e in vwap_1btc) / c_den
                errs["core4_1btc_mid"].append((val - s_c1) / val * 1e4)
            c_den_top = sum(cw[e] for e in cw if e in mids)
            if c_den_top > 0:
                s_ct = sum(cw[e] * mids[e] for e in cw if e in mids) / c_den_top
                errs["core4_top_mid"].append((val - s_ct) / val * 1e4)

    for k, v in errs.items():
        a = np.array(v)
        # Demeaned sd (what Kalman removes bias from) and raw rmse
        print(
            f"  {k:18s} (n={a.size:4d}): bias={a.mean():+.3f} bp, sd={a.std(ddof=1):.3f} bp, "
            f"rmse={np.sqrt(np.mean(a*a)):.3f} bp, p95|e|={np.percentile(np.abs(a),95):.3f} bp"
        )


if __name__ == "__main__":
    check_live_se()
    analyze_nowcast_composites()
    analyze_books_ws()
