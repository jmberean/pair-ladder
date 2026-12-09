# ruff: noqa: E501
"""Consistency round (Dec 9): ways to finish a round trip before T-90 (odd fill counts lose).

Live posture (band exception, T-90 flatten, fee 0.11), Dec 6 to 8; Dec 7 explore, Dec 8 confirm.
Variants: stronger inventory lean (inv_gamma, late_gamma_mult), inventory cap q_max 1 / 2, the
filled side flat for fill_pause_s, and the closing quote priced close_inside_c more aggressively.
Per variant: mean, win share of traded windows, odd-fill share, paired diff vs live by day.

    nice -n 19 uv run python scripts/consistency_sweep_20261209.py [--variants a,b] [--days ...]
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

FEE = {"api_taker_theta": 0.11, "taker_rebate": 0.0}
POST = {"reduce_outside_band": True, "flatten_at_s": 90.0}
V = {
    "live": ({}, {}),
    "gamma_0.05": ({"inv_gamma": 0.05}, {}),
    "gamma_0.10": ({"inv_gamma": 0.10}, {}),
    "late_mult_8": ({"late_gamma_mult": 8.0}, {}),
    "qmax_1": ({"q_max": 1.0}, {}),
    "qmax_2": ({"q_max": 2.0}, {}),
    "fill_pause_5": ({"fill_pause_s": 5.0}, {}),
    "fill_pause_15": ({"fill_pause_s": 15.0}, {}),
    "close_inside_1": ({}, {"close_inside_c": 1.0}),
    "close_inside_2": ({}, {"close_inside_c": 2.0}),
    # wave 2
    "close_inside_3": ({}, {"close_inside_c": 3.0}),
    "close_inside_5": ({}, {"close_inside_c": 5.0}),
    "g05_ci2": ({"inv_gamma": 0.05}, {"close_inside_c": 2.0}),
    "g05_ci3": ({"inv_gamma": 0.05}, {"close_inside_c": 3.0}),
    "qmax1_ci2": ({"q_max": 1.0}, {"close_inside_c": 2.0}),
    "min_spread_2": ({}, {"min_spread_c": 2.0}),
    "ci2_mw25": ({"model_weight": 0.25}, {"close_inside_c": 2.0}),
    # wave 3: ramped concession (room C2)
    "ramp_2": ({}, {"close_ramp_c": 2.0}),
    "ramp_4": ({}, {"close_ramp_c": 4.0}),
    "ramp_6": ({}, {"close_ramp_c": 6.0}),
    "ci1_ramp4": ({}, {"close_inside_c": 1.0, "close_ramp_c": 4.0}),
    "g05_ramp4": ({"inv_gamma": 0.05}, {"close_ramp_c": 4.0}),
    # wave 4: lock in a won window (flat and up >= x cents: stop), or no reopening late
    "lock_1": ({}, {"lock_win_c": 1.0}),
    "lock_3": ({}, {"lock_win_c": 3.0}),
    "lock_5": ({}, {"lock_win_c": 5.0}),
    "lock_10": ({}, {"lock_win_c": 10.0}),
    "flat_120": ({}, {"lock_flat_after_s": 120.0}),
    "flat_180": ({}, {"lock_flat_after_s": 180.0}),
    "lock_3_flat_150": ({}, {"lock_win_c": 3.0, "lock_flat_after_s": 150.0}),
    "lock_3_ramp6": ({}, {"lock_win_c": 3.0, "close_ramp_c": 6.0}),
    # wave 5: combos
    "lock_1_ramp6": ({}, {"lock_win_c": 1.0, "close_ramp_c": 6.0}),
    "lock_1_ramp4": ({}, {"lock_win_c": 1.0, "close_ramp_c": 4.0}),
    "lock_1_ramp8": ({}, {"lock_win_c": 1.0, "close_ramp_c": 8.0}),
    "lock_1_ramp6_mw25": ({"model_weight": 0.25}, {"lock_win_c": 1.0, "close_ramp_c": 6.0}),
    "lock_1_ramp6_g05": ({"inv_gamma": 0.05}, {"lock_win_c": 1.0, "close_ramp_c": 6.0}),
    # wave 6: base is now [live] lock 1 + ramp 8 (params); old_live turns both off
    "old_live": ({"lock_win_c": 0.0, "close_ramp_c": 0.0}, {}),
    "ramp10": ({"lock_win_c": 0.0, "close_ramp_c": 0.0}, {"lock_win_c": 1.0, "close_ramp_c": 10.0}),
    "ramp12": ({"lock_win_c": 0.0, "close_ramp_c": 0.0}, {"lock_win_c": 1.0, "close_ramp_c": 12.0}),
    "ramp8_qmax1": ({"lock_win_c": 0.0, "close_ramp_c": 0.0, "q_max": 1.0}, {"lock_win_c": 1.0, "close_ramp_c": 8.0}),
    "ramp8_g05": ({"lock_win_c": 0.0, "close_ramp_c": 0.0, "inv_gamma": 0.05}, {"lock_win_c": 1.0, "close_ramp_c": 8.0}),
    "ramp8_lock2": ({"lock_win_c": 0.0, "close_ramp_c": 0.0}, {"lock_win_c": 2.0, "close_ramp_c": 8.0}),
}
for k, (pv, cv) in V.items():
    sw.VARIANTS["c_" + k] = ({**FEE, **pv}, {**POST, **cv})


def job(a):
    return sw.run_one(*a, None)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="2026-12-06,2026-12-07,2026-12-08")
    ap.add_argument("--variants", default=",".join(V))
    ap.add_argument("--jobs", type=int, default=5)
    a = ap.parse_args()
    days, names = a.days.split(","), ["c_" + v for v in a.variants.split(",")]
    if "c_live" not in names:
        names.insert(0, "c_live")
    with ProcessPoolExecutor(a.jobs) as ex:
        res = list(ex.map(job, [(d, v) for d in days for v in names]))
    R = {(r["day"], r["variant"]): {w["slug"]: w for w in r["per_window"]} for r in res}
    common = [(d, s) for d in days for s in R[(d, "c_live")] if all(s in R[(d, v)] for v in names)]
    dd = np.array([d for d, _ in common])
    b = np.array([R[(d, "c_live")][s]["pnl"] for d, s in common])
    rng = np.random.default_rng(7)
    print(f"windows {len(common)}")
    for v in names:
        p = np.array([R[(d, v)][s]["pnl"] for d, s in common])
        f = np.array([R[(d, v)][s]["fills"] for d, s in common])
        tr = f > 0
        diff = p - b
        bs = [diff[rng.integers(0, len(diff), len(diff))].mean() for _ in range(3000)]
        per = "  ".join(f"{d[5:]} {100 * diff[dd == d].mean():+.1f}c/{100 * np.mean(p[(dd == d) & tr] > 0):.0f}%" for d in days)
        print(f"{v:>17}: mean {100 * p.mean():+6.2f}c sd ${p.std():.2f} win% {100 * np.mean(p[tr] > 0):5.1f} (n {tr.sum()}) "
              f"odd {100 * np.mean(f[tr] % 2 == 1):4.1f}% | vs live {100 * diff.mean():+6.2f}c [{100 * np.percentile(bs, 2.5):+.2f}, {100 * np.percentile(bs, 97.5):+.2f}] | {per}")


if __name__ == "__main__":
    main()
