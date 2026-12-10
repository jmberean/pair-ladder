# ruff: noqa: E501, E702
"""Left-tail check for the Dec 9 holdout (pre-registered): mean of the worst 10% of windows, per-window sd and
mean, live posture vs band and band + mid cap 10c, fixed sim (live cadence, no queue credit).

Gemini audit #18: the sd and the worst-10% mean are printed twice, over all windows and over the
windows the variant traded (a variant that abstains from the bad windows looks better on the
all-window numbers alone). Also P(pnl < -25c) per 100 windows, all windows.

    nice -n 19 uv run python scripts/tail_check_20261209.py [--day 2026-12-09]
"""
from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import room_bench as rb  # noqa: E402

BASE = {"live_cadence": True, "queue_credit": False}
V = {"live": ({}, {}),
     "band": ({"min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}, {}),
     "d10mid_band": ({"min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}, {"delta_cap_c": 10.0, "delta_cap_src": "mid"})}


def summarize(p: np.ndarray, f: np.ndarray) -> dict:
    """Per-window pnl `p` and fill counts `f` (aligned) -> the tail numbers, in dollars."""
    tr = f > 0
    k = max(1, int(round(0.1 * len(p))))
    pt = p[tr]
    kt = max(1, int(round(0.1 * len(pt)))) if len(pt) else 0
    return {"n": len(p), "mean": float(p.mean()), "sd": float(p.std()),
            "worst10": float(np.sort(p)[:k].mean()),
            "traded": int(tr.sum()),
            "sd_traded": float(pt.std()) if len(pt) else float("nan"),
            "worst10_traded": float(np.sort(pt)[:kt].mean()) if len(pt) else float("nan"),
            "win": float(np.mean(pt > 0)) if len(pt) else float("nan"),
            "worst": float(p.min()),
            "p_lt_m25_per100": 100 * float(np.mean(p < -0.25))}


def job(a):
    day, name = a
    pv, cv = V[name]
    return name, rb.run_job((day, name, pv, cv, BASE))["w"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="2026-12-09")
    a = ap.parse_args()
    with ProcessPoolExecutor(3) as ex:
        res = dict(ex.map(job, [(a.day, n) for n in V]))
    common = sorted(set.intersection(*(set(r) for r in res.values())))
    print(f"{a.day}: {len(common)} windows")
    for n, r in res.items():
        p = np.array([r[s][0] for s in common]); f = np.array([r[s][1] for s in common])
        t = summarize(p, f)
        print(f"{n:12} mean {100 * t['mean']:+6.2f}c  sd {100 * t['sd']:5.1f}c  worst-10% mean {100 * t['worst10']:+7.1f}c  "
              f"traded {t['traded']}  win {100 * t['win']:.0f}%  worst {100 * t['worst']:+.0f}c")
        print(f"{'':12} traded only:  sd {100 * t['sd_traded']:5.1f}c  worst-10% mean {100 * t['worst10_traded']:+7.1f}c")
        print(f"{'':12} all windows: P(pnl < -25c) {t['p_lt_m25_per100']:.1f} per 100 windows")


if __name__ == "__main__":
    main()
