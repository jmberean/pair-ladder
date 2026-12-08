"""W3.2 (own check): is the live per-second volatility (EWMA, 5 s returns, hl 300 s) biased low?

Three views, all window-clustered (one cluster per 5 m window; cluster-t, census/stats.py):

1. Live implied ratio (data/live_us/live/model_*.jsonl series + decisions_*.jsonl sigma_bp).
   The live model's expected settlement D = E[D] is the same for the model and the venue mid,
   so z = E[D] / (sigma S) gives sigma_implied / sigma_model = z_model / z_mid (S = the grid sd
   per unit sigma). Only seconds with |z| >= 0.2 and equal signs are used (the ratio is
   unstable near 50c). A ratio above 1 means the venue mid is consistent with more vol than the
   model used.

2. Tape implied ratio (analytics/tape.py clean windows, the same identity with the tape's p_model,
   which uses the live EWMA on the proxy).

3. Cold start: EWMA started at a given second (as the app's IndexFeed does, from the first
   return) against the EWMA warmed for an hour, at +60, +300 and +900 s, on gap-free proxy
   history (brti_proxy_ws, whole seconds). Bias and spread of log(cold / warm).

Caveat that applies to 1 and 2: the venue mid is a market belief, not the truth. Market
mispricing away from 50c (favourite-longshot style) moves the implied sigma without any change
in vol, so the ratio is a market-consistency check, not a realised-vol check.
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

from census.stats import cluster_t_ratio  # noqa: E402
from model.volatility import ewma_variance  # noqa: E402


def ci_mean(vals_by_win: dict[str, list[float]]) -> str:
    keys = sorted(vals_by_win)
    if len(keys) < 2:
        return "too few windows"
    means = np.array([np.mean(vals_by_win[k]) for k in keys])
    n_obs = sum(len(vals_by_win[k]) for k in keys)
    # per-window sums and counts: the cluster-t ratio gives the mean of the window means
    num = [float(np.sum(vals_by_win[k])) for k in keys]
    den = [float(len(vals_by_win[k])) for k in keys]
    m, lo, hi, _ = cluster_t_ratio(num, den)
    return f"{m:.4f} [{lo:.4f}, {hi:.4f}] (win={len(keys)}, obs={n_obs}, sd_win={means.std(ddof=1):.4f})"


def live_ratio() -> None:
    print("=== 1. LIVE: implied / model sigma = z_model / z_mid (model_*.jsonl) ===")
    sig: dict[tuple[str, str, int], float] = {}
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/decisions_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "decision" and r.get("sigma_bp") is not None:
                    sig[(r["run"], r["slug"], int(round(r["t"])))] = float(r["sigma_bp"])
    rows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/model_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "series" and r.get("p_model") is not None and r.get("mid") is not None:
                    rows[(r["run"], r["slug"])].append(r)
    by_left: dict[str, dict[str, list[float]]] = {
        "20-100s": defaultdict(list), "100-200s": defaultdict(list), "200-300s": defaultdict(list),
        "all": defaultdict(list),
    }
    sig_all: list[float] = []
    n_used = 0
    for (run, slug), recs in rows.items():
        for r in recs:
            if r["left_s"] < 20:
                continue
            s_live = sig.get((run, slug, int(round(r["t"]))))
            if s_live is None:
                continue
            pm, mm = r["p_model"], r["mid"]
            if not (0.005 < pm < 0.995 and 0.015 < mm < 0.985):
                continue
            zp, zm = float(norm.ppf(pm)), float(norm.ppf(mm))
            if abs(zm) < 0.2 or abs(zp) < 0.2 or np.sign(zp) != np.sign(zm):
                continue
            lr = math.log(zp / zm)   # log(sigma_implied / sigma_model)
            key = f"{run}:{slug}"
            n_used += 1
            sig_all.append(s_live)
            lb = "20-100s" if r["left_s"] < 100 else ("100-200s" if r["left_s"] < 200 else "200-300s")
            by_left[lb][key].append(lr)
            by_left["all"][key].append(lr)
    print(f"seconds used: {n_used} (with a live sigma and |z| >= 0.2)")
    print(f"live sigma_bp: p10={np.percentile(sig_all, 10):.3f} p50={np.median(sig_all):.3f} "
          f"p90={np.percentile(sig_all, 90):.3f}")
    for lb in ("all", "20-100s", "100-200s", "200-300s"):
        vals = by_left[lb]
        if not vals:
            continue
        # mean of log ratio per window -> exp gives the typical implied/model ratio
        print(f"  time left {lb:9s}: mean log(implied/model) {ci_mean(vals)}")
        allv = [v for vs in vals.values() for v in vs]
        print(f"      median implied/model ratio = {math.exp(float(np.median(allv))):.3f}")


def tape_ratio() -> None:
    from analytics.tape import load_tape  # heavy

    print("\n=== 2. TAPE: implied / model sigma = z_model / z_mid (clean recorded windows) ===")
    tape = load_tape(ROOT / "data", "btc-5m", with_model=True)
    vals: dict[str, list[float]] = defaultdict(list)
    for w in tape.windows:
        s = w.grid_s.astype(float)
        mid = w.mid.asof(s * 1000.0, max_age_ms=2000.0)
        pm = w.p_model
        left = w.end - s
        ok = np.isfinite(mid) & np.isfinite(pm) & (left >= 20) & (left <= 280)
        ok &= (mid > 0.015) & (mid < 0.985) & (pm > 0.005) & (pm < 0.995)
        zm = norm.ppf(mid[ok])
        zp = norm.ppf(pm[ok])
        good = (np.abs(zm) >= 0.2) & (np.abs(zp) >= 0.2) & (np.sign(zm) == np.sign(zp))
        if good.any():
            vals[w.slug].extend(np.log(zp[good] / zm[good]).tolist())
    print(f"windows with usable seconds: {len(vals)}")
    print(f"  mean log(implied/model): {ci_mean(vals)}")
    allv = [v for vs in vals.values() for v in vs]
    print(f"  median implied/model = {math.exp(float(np.median(allv))):.3f}; "
          f"implied < model in {100 * np.mean(np.array(allv) < 0):.1f}% of seconds")


def cold_start() -> None:
    print("\n=== 3. COLD START: EWMA from the first return vs EWMA warmed one hour (proxy, gap-free) ===")
    files = sorted(glob.glob(str(ROOT / "data/index/btc-usd/brti_proxy_ws/**/*.parquet"), recursive=True))
    df = (pl.concat([pl.read_parquet(f, columns=["calc_ms", "value"]) for f in files])
          .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
          .select((pl.col("calc_ms") // 1000).alias("s"), "value").unique("s").sort("s"))
    s_all = df["s"].to_numpy().astype(np.int64)
    v_all = df["value"].to_numpy().astype(float)
    brk = np.flatnonzero(np.diff(s_all) > 10)
    starts = np.concatenate(([0], brk + 1))
    ends = np.concatenate((brk + 1, [s_all.size]))
    res = {60: [], 300: [], 900: []}
    vres: dict[int, list[tuple[float, float]]] = {60: [], 300: [], 900: []}
    n_starts = 0
    for st, en in zip(starts, ends, strict=True):
        t_seg, v_seg = s_all[st:en], v_all[st:en]
        if t_seg[-1] - t_seg[0] < 3600 + 900:
            continue
        grid = np.arange(t_seg[0], t_seg[-1] + 1)
        pmap = dict(zip(t_seg.tolist(), v_seg.tolist(), strict=True))
        x = np.array([pmap.get(int(t), np.nan) for t in grid])
        idx = np.where(np.isnan(x), 0, np.arange(x.size))
        np.maximum.accumulate(idx, out=idx)
        x = x[idx]
        warm = ewma_variance(x, ret_s=5, halflife_s=300.0)
        for t0_i in range(3600, x.size - 900, 900):
            n_starts += 1
            cold = ewma_variance(x[t0_i:], ret_s=5, halflife_s=300.0)
            for h in (60, 300, 900):
                jc = h   # index into the cold series at t0 + h
                jw = t0_i + h
                if jc < cold.size and np.isfinite(cold[jc]) and np.isfinite(warm[jw]) and warm[jw] > 0:
                    res[h].append(0.5 * math.log(cold[jc] / warm[jw]))  # log sigma ratio
                    vres[h].append((cold[jc], warm[jw]))
    print(f"start points (gap-free, >=1 h before): {n_starts}")
    for h in (60, 300, 900):
        a = np.array(res[h])
        if a.size == 0:
            continue
        print(f"  +{h:3d} s after start: n={a.size}  mean log(sigma_cold/sigma_warm)={a.mean():+.3f} "
              f"(ratio {math.exp(a.mean()):.3f}), sd={a.std(ddof=1):.3f}, "
              f"p10/p90 ratio {math.exp(np.percentile(a, 10)):.2f}/{math.exp(np.percentile(a, 90)):.2f}")
        v = np.array(vres[h])
        print(f"      variance ratio of means cold/warm = {v[:, 0].mean() / v[:, 1].mean():.3f} "
              f"(unbiased variance would give 1.000; the log ratio is pulled down by one-return noise)")


def live_start() -> None:
    print("\n=== 4. LIVE RUN STARTS: sigma_bp in the first 5 min vs minutes 10-15 of the same run ===")
    by_run: dict[str, list[tuple[float, float]]] = defaultdict(list)
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/decisions_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "decision" and r.get("sigma_bp") is not None:
                    by_run[r["run"]].append((float(r["t"]), float(r["sigma_bp"])))
    early_all, late_all = [], []
    for run, recs in sorted(by_run.items()):
        recs.sort()
        t0 = recs[0][0]
        early = [s for t, s in recs if t - t0 < 300]
        late = [s for t, s in recs if 600 <= t - t0 < 900]
        if not early or not late:
            print(f"  {run}: early n={len(early)} late n={len(late)} (not comparable)")
            continue
        e_med, l_med = float(np.median(early)), float(np.median(late))
        early_all.append(math.log(e_med / l_med))
        print(f"  {run}: first sigma after {min(t for t, _ in recs) - t0:.0f}s; early(0-5m) median {e_med:.3f} "
              f"p10 {np.percentile(early, 10):.3f} p90 {np.percentile(early, 90):.3f}; "
              f"late(10-15m) median {l_med:.3f}; ratio {e_med / l_med:.3f}")
    if len(early_all) >= 2:
        a = np.array(early_all)
        print(f"  runs comparable: {a.size}; mean log(early/late) = {a.mean():+.3f} "
              f"(ratio {math.exp(a.mean()):.3f}), sd {a.std(ddof=1):.3f}  (run-clustered)")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("live", "all"):
        live_ratio()
    if which in ("cold", "all"):
        cold_start()
    if which in ("tape", "all"):
        tape_ratio()
    if which in ("start", "all"):
        live_start()
