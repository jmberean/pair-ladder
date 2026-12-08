"""W3.1: Spot propagation scaling (spot_propagated_mid) audit.

Regresses venue mid z-change (d_z_mid = Phi^-1(mid_{t+dt}) - Phi^-1(mid_t)) on model z-change
(d_z_model = Phi^-1(p_model_{t+dt}) - Phi^-1(p_model_t)) over dt in {1, 2, 5} s using:
  1. Recorded clean BTC-5m windows (analytics/tape.py: books + brti_nowcast_ws + brti_proxy_ws).
  2. Live runs (data/live_us/live/model_*.jsonl + decisions_*.jsonl).

Buckets slopes by |z_model - z_mid|, |p_model - mid|, and t_left, with window-clustered CIs
(census/stats.py:cluster_t_ratio). Also compares d_z vs d_p propagation error.
"""

from __future__ import annotations

import glob
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analytics.tape import load_tape  # noqa: E402
from census.stats import cluster_t_ratio  # noqa: E402
from strategy.live.fair import spot_propagated_mid  # noqa: E402


def probit_arr(p: np.ndarray) -> np.ndarray:
    return norm.ppf(np.clip(p, 1e-6, 1.0 - 1e-6))


def clustered_slope(
    windows: list[tuple[str, np.ndarray, np.ndarray]],
) -> dict:
    """Through-origin OLS slope sum(xy)/sum(x^2) with window-clustered 95% t-CI."""
    num_w = []
    den_w = []
    n_obs = 0
    for _, x, y in windows:
        if x.size == 0:
            continue
        num_w.append(float(np.dot(x, y)))
        den_w.append(float(np.dot(x, x)))
        n_obs += int(x.size)
    g = len(num_w)
    if g < 2 or sum(den_w) <= 0:
        return {"n_win": g, "n_obs": n_obs, "beta": math.nan, "lo": math.nan, "hi": math.nan}
    beta, lo, hi, _ = cluster_t_ratio(num_w, den_w)
    return {"n_win": g, "n_obs": n_obs, "beta": beta, "lo": lo, "hi": hi}


def clustered_mean(
    windows: list[tuple[str, np.ndarray]],
) -> dict:
    """Mean with window-clustered 95% t-CI."""
    num_w = []
    den_w = []
    n_obs = 0
    for _, v in windows:
        if v.size == 0:
            continue
        num_w.append(float(np.sum(v)))
        den_w.append(float(v.size))
        n_obs += int(v.size)
    g = len(num_w)
    if g < 2 or sum(den_w) <= 0:
        return {"n_win": g, "n_obs": n_obs, "mean": math.nan, "lo": math.nan, "hi": math.nan}
    m, lo, hi, _ = cluster_t_ratio(num_w, den_w)
    return {"n_win": g, "n_obs": n_obs, "mean": m, "lo": lo, "hi": hi}


def fmt(s: dict, key: str = "beta") -> str:
    v = s[key]
    if not math.isfinite(v):
        return f"n_win={s['n_win']} n_obs={s['n_obs']} NaN"
    return f"{v:.3f} [{s['lo']:.3f}, {s['hi']:.3f}] (win={s['n_win']}, obs={s['n_obs']})"


def analyze_recorded_tape() -> None:
    print("=== 1. RECORDED TAPE (analytics/tape.py clean BTC-5m windows) ===")
    tape = load_tape("data", "btc-5m", with_model=True)
    print(f"Loaded {len(tape.windows)} clean windows; dropped={len(tape.dropped)}")
    if tape.windows:
        starts = [w.start for w in tape.windows]
        print(f"Time span: {min(starts)} .. {max(starts)}")

    # Build 1-second aligned samples within each window (avoiding stale books > 2s or boundary edges)
    for dt in (1, 2, 5):
        all_z, all_p = [], []
        by_dz_gap: dict[str, list] = defaultdict(list)
        by_dp_gap: dict[str, list] = defaultdict(list)
        by_tleft: dict[str, list] = defaultdict(list)
        by_mid_band: dict[str, list] = defaultdict(list)
        mse_z_win, mse_p_win, mse_0_win, mse_half_win = [], [], [], []
        active_z_win = []

        for w in tape.windows:
            # Grid seconds with valid p_model
            s = w.grid_s
            pm = w.p_model
            # Evaluate venue mid at s*1000 (fresh within 2000 ms)
            mid_s = w.mid.asof(s * 1000.0, max_age_ms=2000.0)
            ok = np.isfinite(pm) & np.isfinite(mid_s) & (pm > 0.005) & (pm < 0.995) & (mid_s > 0.015) & (mid_s < 0.985)
            # Align t and t+dt
            idx0 = np.arange(0, s.size - dt)
            idx1 = idx0 + dt
            valid = ok[idx0] & ok[idx1]
            # Also require left_s >= 15 at t+dt (avoid last-15s settlement pin) and elapsed >= 5s
            t_left = w.end - s[idx0]
            elapsed = s[idx0] - w.start
            valid &= (t_left >= 20) & (elapsed >= 5)
            if not np.any(valid):
                continue

            i0, i1 = idx0[valid], idx1[valid]
            m0, m1 = mid_s[i0], mid_s[i1]
            p0, p1 = pm[i0], pm[i1]
            zm0, zm1 = probit_arr(m0), probit_arr(m1)
            zp0, zp1 = probit_arr(p0), probit_arr(p1)

            dz_mid = zm1 - zm0
            dz_mod = zp1 - zp0
            dp_mid = m1 - m0
            dp_mod = p1 - p0
            z_gap = np.abs(zp0 - zm0)
            p_gap = np.abs(p0 - m0)
            tl = w.end - s[i0]

            all_z.append((w.slug, dz_mod, dz_mid))
            all_p.append((w.slug, dp_mod, dp_mid))

            # Active spot move filter (|dz_mod| >= 0.02)
            act = np.abs(dz_mod) >= 0.02
            if np.any(act):
                active_z_win.append((w.slug, dz_mod[act], dz_mid[act]))

            # Prediction MSE of mid_1 using z-prop vs p-prop vs no-prop (in cents^2)
            pred_z = np.array([spot_propagated_mid(float(a), float(b), float(c)) for a, b, c in zip(m0, p1, p0)])
            pred_p = np.clip(m0 + (p1 - p0), 0.01, 0.99)
            pred_half = norm.cdf(np.clip(zm0 + 0.5 * dz_mod, -5.0, 5.0))
            mse_z_win.append((w.slug, ((m1 - pred_z) * 100.0) ** 2))
            mse_p_win.append((w.slug, ((m1 - pred_p) * 100.0) ** 2))
            mse_0_win.append((w.slug, ((m1 - m0) * 100.0) ** 2))
            mse_half_win.append((w.slug, ((m1 - pred_half) * 100.0) ** 2))

            for label, mask in [
                ("<0.25", z_gap < 0.25),
                ("0.25-0.75", (z_gap >= 0.25) & (z_gap < 0.75)),
                (">=0.75", z_gap >= 0.75),
            ]:
                if np.any(mask):
                    by_dz_gap[label].append((w.slug, dz_mod[mask], dz_mid[mask]))

            for label, mask in [
                ("<0.05", p_gap < 0.05),
                ("0.05-0.15", (p_gap >= 0.05) & (p_gap < 0.15)),
                (">=0.15", p_gap >= 0.15),
            ]:
                if np.any(mask):
                    by_dp_gap[label].append((w.slug, dz_mod[mask], dz_mid[mask]))

            for label, mask in [
                ("200-300s", tl >= 200),
                ("100-200s", (tl >= 100) & (tl < 200)),
                ("20-100s", tl < 100),
            ]:
                if np.any(mask):
                    by_tleft[label].append((w.slug, dz_mod[mask], dz_mid[mask]))

            abs_m = np.abs(m0 - 0.5)
            for label, mask in [
                ("in_band(0.2-0.4)", (abs_m >= 0.20) & (abs_m <= 0.40)),
                ("near_50(<0.2)", abs_m < 0.20),
                ("tail(>0.4)", abs_m > 0.40),
            ]:
                if np.any(mask):
                    by_mid_band[label].append((w.slug, dz_mod[mask], dz_mid[mask]))

        print(f"\n--- dt = {dt} s ---")
        print(f"  Overall d_z_mid ~ d_z_model:  {fmt(clustered_slope(all_z))}")
        print(f"  Active(|dz|>=0.02) d_z slope: {fmt(clustered_slope(active_z_win))}")
        print(f"  Overall d_p_mid ~ d_p_model:  {fmt(clustered_slope(all_p))}")
        print("  By |z_model - z_mid|:")
        for k in ("<0.25", "0.25-0.75", ">=0.75"):
            print(f"    {k:12s}: {fmt(clustered_slope(by_dz_gap[k]))}")
        print("  By |p_model - mid|:")
        for k in ("<0.05", "0.05-0.15", ">=0.15"):
            print(f"    {k:12s}: {fmt(clustered_slope(by_dp_gap[k]))}")
        print("  By t_left:")
        for k in ("200-300s", "100-200s", "20-100s"):
            print(f"    {k:12s}: {fmt(clustered_slope(by_tleft[k]))}")
        print("  By |mid - 0.5|:")
        for k in ("near_50(<0.2)", "in_band(0.2-0.4)", "tail(>0.4)"):
            print(f"    {k:18s}: {fmt(clustered_slope(by_mid_band[k]))}")
        print(
            f"  Mid prediction MSE (c^2): no_prop={fmt(clustered_mean(mse_0_win), 'mean')} | "
            f"z_prop(b=1)={fmt(clustered_mean(mse_z_win), 'mean')} | "
            f"z_prop(b=0.5)={fmt(clustered_mean(mse_half_win), 'mean')} | "
            f"p_prop={fmt(clustered_mean(mse_p_win), 'mean')}"
        )


def analyze_live_runs() -> None:
    print("\n=== 2. LIVE RUNS (data/live_us/live/model_*.jsonl) ===")
    rows_by_win: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for path in sorted(glob.glob("data/live_us/live/model_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") != "series":
                    continue
                if r.get("p_model") is None or r.get("mid") is None:
                    continue
                rows_by_win[(r["run"], r["slug"])].append(r)

    print(f"Live (run, slug) windows with p_model & mid: {len(rows_by_win)}")
    for dt_target in (1, 2, 5):
        all_z, all_p = [], []
        by_dz_gap: dict[str, list] = defaultdict(list)
        by_tleft: dict[str, list] = defaultdict(list)
        mse_z_win, mse_p_win, mse_0_win = [], [], []

        for (run, slug), recs in sorted(rows_by_win.items()):
            recs.sort(key=lambda x: x["t"])
            ts = np.array([x["t"] for x in recs], dtype=float)
            pm = np.array([x["p_model"] for x in recs], dtype=float)
            mid = np.array([x["mid"] for x in recs], dtype=float)
            left = np.array([x["left_s"] for x in recs], dtype=float)
            ok = (pm > 0.005) & (pm < 0.995) & (mid > 0.015) & (mid < 0.985) & (left >= 20)
            dz_m_l, dz_p_l, dp_m_l, dp_p_l, zg_l, tl_l = [], [], [], [], [], []
            pred_z_l, pred_p_l, m1_l, m0_l = [], [], [], []

            for i in range(len(ts)):
                if not ok[i]:
                    continue
                # Find first j with ts[j] - ts[i] in [dt - 0.35, dt + 0.45]
                j = int(np.searchsorted(ts, ts[i] + dt_target - 0.35))
                if j >= len(ts):
                    continue
                dt = ts[j] - ts[i]
                if dt > dt_target + 0.45 or not ok[j]:
                    continue
                zm0, zm1 = float(norm.ppf(mid[i])), float(norm.ppf(mid[j]))
                zp0, zp1 = float(norm.ppf(pm[i])), float(norm.ppf(pm[j]))
                dz_m_l.append(zm1 - zm0)
                dz_p_l.append(zp1 - zp0)
                dp_m_l.append(mid[j] - mid[i])
                dp_p_l.append(pm[j] - pm[i])
                zg_l.append(abs(zp0 - zm0))
                tl_l.append(left[i])
                pred_z_l.append(spot_propagated_mid(float(mid[i]), float(pm[j]), float(pm[i])))
                pred_p_l.append(min(max(float(mid[i] + pm[j] - pm[i]), 0.01), 0.99))
                m1_l.append(mid[j])
                m0_l.append(mid[i])

            if not dz_m_l:
                continue
            cid = f"{run}:{slug}"
            dz_m = np.array(dz_m_l)
            dz_p = np.array(dz_p_l)
            dp_m = np.array(dp_m_l)
            dp_p = np.array(dp_p_l)
            zg = np.array(zg_l)
            tl = np.array(tl_l)
            m1_a = np.array(m1_l)
            m0_a = np.array(m0_l)

            all_z.append((cid, dz_p, dz_m))
            all_p.append((cid, dp_p, dp_m))
            mse_z_win.append((cid, ((m1_a - np.array(pred_z_l)) * 100.0) ** 2))
            mse_p_win.append((cid, ((m1_a - np.array(pred_p_l)) * 100.0) ** 2))
            mse_0_win.append((cid, ((m1_a - m0_a) * 100.0) ** 2))

            for label, mask in [
                ("<0.25", zg < 0.25),
                ("0.25-0.75", (zg >= 0.25) & (zg < 0.75)),
                (">=0.75", zg >= 0.75),
            ]:
                if np.any(mask):
                    by_dz_gap[label].append((cid, dz_p[mask], dz_m[mask]))

            for label, mask in [
                ("200-300s", tl >= 200),
                ("100-200s", (tl >= 100) & (tl < 200)),
                ("20-100s", tl < 100),
            ]:
                if np.any(mask):
                    by_tleft[label].append((cid, dz_p[mask], dz_m[mask]))

        print(f"\n--- Live dt ~ {dt_target} s ---")
        print(f"  Overall d_z_mid ~ d_z_model: {fmt(clustered_slope(all_z))}")
        print(f"  Overall d_p_mid ~ d_p_model: {fmt(clustered_slope(all_p))}")
        for k in ("<0.25", "0.25-0.75", ">=0.75"):
            print(f"    |z_gap| {k:10s}: {fmt(clustered_slope(by_dz_gap[k]))}")
        for k in ("200-300s", "100-200s", "20-100s"):
            print(f"    t_left  {k:10s}: {fmt(clustered_slope(by_tleft[k]))}")
        print(
            f"  Mid MSE (c^2): no_prop={fmt(clustered_mean(mse_0_win), 'mean')} | "
            f"z_prop={fmt(clustered_mean(mse_z_win), 'mean')} | "
            f"p_prop={fmt(clustered_mean(mse_p_win), 'mean')}"
        )


def analyze_intra_frame_prop() -> None:
    """Check how often spot_propagated_mid fires in live decisions_*.jsonl and by how much."""
    print("\n=== 3. LIVE INTRA-FRAME PROPAGATION IN decisions_*.jsonl ===")
    diffs_by_win: dict[str, list[float]] = defaultdict(list)
    large_events = []
    total = 0
    with_both = 0
    for path in sorted(glob.glob("data/live_us/live/decisions_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") != "decision":
                    continue
                total += 1
                pf = r.get("p_fair")
                pm = r.get("p_model")
                v = r.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                if pf is None or pm is None or bid is None or ask is None:
                    continue
                with_both += 1
                mid = 0.5 * (bid + ask)
                diff_c = (pf - mid) * 100.0
                diffs_by_win[f"{r['run']}:{r['slug']}"].append(abs(diff_c))
                if abs(diff_c) >= 2.0:
                    large_events.append((r["run"], r["slug"], r.get("left_s"), mid, pm, pf, diff_c, v.get("age_ms")))
    all_abs = [d for vs in diffs_by_win.values() for d in vs]
    if all_abs:
        arr = np.array(all_abs)
        print(
            f"Decisions total={total}, with p_fair/p_model/mid={with_both} across {len(diffs_by_win)} (run,slug) windows."
        )
        print(
            f"|p_fair - mid| (cents): mean={arr.mean():.3f}, p50={np.median(arr):.3f}, "
            f"p90={np.percentile(arr, 90):.3f}, p99={np.percentile(arr, 99):.3f}, max={arr.max():.3f}"
        )
        print(f"Events with |p_fair - mid| >= 2.0c: {len(large_events)} ({100*len(large_events)/len(arr):.2f}%)")
        for ev in large_events[:8]:
            print(f"  sample: run={ev[0]} slug={ev[1]} left={ev[2]} mid={ev[3]:.3f} p_mod={ev[4]:.3f} p_fair={ev[5]:.3f} diff={ev[6]:+.2f}c age_ms={ev[7]}")


def analyze_vol_disagreement() -> None:
    """Check how model vs market vol disagreement drives |z_model - z_mid| and slope beta."""
    print("\n=== 4. VOLATILITY DISAGREEMENT & DAMPED PROPAGATION CHECK ===")
    # On live runs, join decisions (sigma_bp) with model series by (run, slug, round(t))
    dec_sig = {}
    for path in sorted(glob.glob("data/live_us/live/decisions_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "decision" and r.get("sigma_bp") is not None:
                    dec_sig[(r["run"], r["slug"], int(round(r["t"])))] = float(r["sigma_bp"])

    rows_by_win: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for path in sorted(glob.glob("data/live_us/live/model_*.jsonl")):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "series" and r.get("p_model") is not None and r.get("mid") is not None:
                    rows_by_win[(r["run"], r["slug"])].append(r)

    by_sig_regime: dict[str, list] = defaultdict(list)
    by_zratio: dict[str, list] = defaultdict(list)
    mse_by_beta: dict[float, list] = defaultdict(list)
    mse_z_capped: list = []

    for (run, slug), recs in sorted(rows_by_win.items()):
        recs.sort(key=lambda x: x["t"])
        cid = f"{run}:{slug}"
        xs_all, ys_all, m0_all, m1_all, p0_all, p1_all = [], [], [], [], [], []
        for i in range(len(recs) - 1):
            r0, r1 = recs[i], recs[i + 1]
            dt = r1["t"] - r0["t"]
            if not (0.65 <= dt <= 1.45) or r0["left_s"] < 20:
                continue
            m0, m1 = r0["mid"], r1["mid"]
            p0, p1 = r0["p_model"], r1["p_model"]
            if not (0.015 < m0 < 0.985 and 0.015 < m1 < 0.985 and 0.005 < p0 < 0.995 and 0.005 < p1 < 0.995):
                continue
            zm0, zm1 = float(norm.ppf(m0)), float(norm.ppf(m1))
            zp0, zp1 = float(norm.ppf(p0)), float(norm.ppf(p1))
            dz_m, dz_p = zm1 - zm0, zp1 - zp0
            xs_all.append(dz_p)
            ys_all.append(dz_m)
            m0_all.append(m0)
            m1_all.append(m1)
            p0_all.append(p0)
            p1_all.append(p1)
            sig = dec_sig.get((run, slug, int(round(r0["t"]))))
            if sig is not None:
                lbl = "<1.2bp" if sig < 1.2 else ("1.2-2.5bp" if sig < 2.5 else ">=2.5bp")
                by_sig_regime[lbl].append((cid, np.array([dz_p]), np.array([dz_m])))
            if abs(zp0) >= 0.3:
                rat = zm0 / zp0
                lbl2 = "over_z(|zm|<0.75|zp|)" if rat < 0.75 else ("match(0.75-1.25)" if rat <= 1.25 else "under_z(|zm|>1.25|zp|)")
                by_zratio[lbl2].append((cid, np.array([dz_p]), np.array([dz_m])))

        if xs_all:
            xa, ya = np.array(xs_all), np.array(ys_all)
            m0a, m1a = np.array(m0_all), np.array(m1_all)
            zm0a = norm.ppf(m0a)
            for b in (0.0, 0.5, 0.7, 0.85, 1.0):
                pred = np.clip(norm.cdf(zm0a + b * xa), 0.01, 0.99)
                mse_by_beta[b].append((cid, ((m1a - pred) * 100.0) ** 2))
            # Z-gap damped: scale dz by clip(abs(zm0/zp0), 0.3, 1.0) when |zp0 - zm0| >= 0.25?
            # Or simple cap |dz| / scale when |zp0 - zm0| >= 0.25
            zp0a = norm.ppf(np.array(p0_all))
            scale = np.where(np.abs(zp0a - zm0a) >= 0.25, 0.65, 1.0)
            pred_c = np.clip(norm.cdf(zm0a + scale * xa), 0.01, 0.99)
            mse_z_capped.append((cid, ((m1a - pred_c) * 100.0) ** 2))

    # Merge per-window arrays in by_sig_regime and by_zratio
    def merge_win(lst):
        by_c = defaultdict(lambda: ([], []))
        for c, x, y in lst:
            by_c[c][0].append(x[0])
            by_c[c][1].append(y[0])
        return [(c, np.array(xs), np.array(ys)) for c, (xs, ys) in by_c.items()]

    print("Live dt~1s slope by model sigma_bp:")
    for lbl in ("<1.2bp", "1.2-2.5bp", ">=2.5bp"):
        print(f"  {lbl:12s}: {fmt(clustered_slope(merge_win(by_sig_regime[lbl])))}")
    print("Live dt~1s slope by z_mid / z_model ratio (|z_model| >= 0.3):")
    for lbl in ("over_z(|zm|<0.75|zp|)", "match(0.75-1.25)", "under_z(|zm|>1.25|zp|)"):
        print(f"  {lbl:24s}: {fmt(clustered_slope(merge_win(by_zratio[lbl])))}")
    print("Live dt~1s Mid MSE (c^2) by propagation beta:")
    for b in (0.0, 0.5, 0.7, 0.85, 1.0):
        print(f"  beta={b:4.2f}: {fmt(clustered_mean(mse_by_beta[b]), 'mean')}")
    print(f"  gap-damped(0.65 if |dz_gap|>=0.25 else 1.0): {fmt(clustered_mean(mse_z_capped), 'mean')}")


if __name__ == "__main__":
    analyze_recorded_tape()
    analyze_live_runs()
    analyze_intra_frame_prop()
    analyze_vol_disagreement()
