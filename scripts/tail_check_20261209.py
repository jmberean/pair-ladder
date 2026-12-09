# ruff: noqa: E501, E702
"""Left-tail check for the Dec 9 holdout (pre-registered): mean of the worst 10% of windows, per-window sd and
mean, live posture vs band and band + mid cap 10c, fixed sim (live cadence, no queue credit).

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
        tr = f > 0
        k = max(1, int(round(0.1 * len(p))))
        print(f"{n:12} mean {100 * p.mean():+6.2f}c  sd {100 * p.std():5.1f}c  worst-10% mean {100 * np.sort(p)[:k].mean():+7.1f}c  "
              f"traded {tr.sum()}  win {100 * np.mean(p[tr] > 0):.0f}%  worst {100 * p.min():+.0f}c")


if __name__ == "__main__":
    main()
