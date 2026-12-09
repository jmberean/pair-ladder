# ruff: noqa: E501, E702, B905
"""Anatomy of losing windows under the live posture (lock 1c + ramp 8c + band exception + T-90 flatten).

Per traded window from the sim (Dec 7 and 8): P&L, fills, peak inventory, whether the T-90 flatten
fired, its fee, round-trip vs leftover split. Where does the loss sit?

    nice -n 19 uv run python scripts/loss_anatomy_20261209.py
"""
from __future__ import annotations

import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import room_bench as rb  # noqa: E402


def job(day):
    return day, rb.run_job((day, "base", {}, {}))


def full(day):
    from dataclasses import replace

    import sim_sweep_20261208 as sw
    p = replace(sw.base_params(), **rb.FEE)
    sw.VARIANTS["base"] = (dict(rb.FEE), {k: getattr(p, k) for k in rb.SHARED})
    return day, sw.run_one(day, "base", None)["per_window"]


def main():
    with ProcessPoolExecutor(2) as ex:
        res = dict(ex.map(full, ["2026-12-07", "2026-12-08"]))
    rows = [w for d in res for w in res[d] if w["fills"] > 0]
    pnl = np.array([w["pnl"] for w in rows]); fills = np.array([w["fills"] for w in rows])
    ex_ = np.array([w["exits"] for w in rows]); fee = np.array([w["exit_fees"] for w in rows])
    rt = np.array([w["rt"] or 0 for w in rows]); lo = np.array([w["lo"] or 0 for w in rows])
    pk = np.array([w["peak_q"] for w in rows])
    L, W = pnl < 0, pnl > 0
    print(f"traded {len(rows)}  won {W.sum()} ({100 * W.mean():.0f}%)  mean {100 * pnl.mean():+.2f}c")
    print(f"sum of wins {100 * pnl[W].sum():+.0f}c (avg {100 * pnl[W].mean():+.1f}c)  sum of losses {100 * pnl[L].sum():+.0f}c (avg {100 * pnl[L].mean():+.1f}c)")
    for name, m in [("losing", L), ("winning", W)]:
        print(f"\n{name} windows (n {m.sum()}):")
        print(f"  flatten fired {100 * (ex_[m] > 0).mean():.0f}%  exit fee avg {100 * fee[m].mean():.2f}c  peak |q| avg {pk[m].mean():.2f}")
        print(f"  round-trip part avg {100 * rt[m].mean():+.1f}c  leftover part avg {100 * lo[m].mean():+.1f}c")
        print("  fills:", {int(k): int(v) for k, v in zip(*np.unique(fills[m], return_counts=True))})
    worst = np.argsort(pnl)[:12]
    print("\n12 worst: pnl c / fills / peak q / flatten / rt c / leftover c / fee c")
    for i in worst:
        print(f"  {100 * pnl[i]:+6.1f} {fills[i]:3d} {pk[i]:4.0f} {int(ex_[i] > 0)} {100 * rt[i]:+6.1f} {100 * lo[i]:+6.1f} {100 * fee[i]:4.1f}")
    # what share of total loss sits in windows that peaked at |q| >= 2 / flattened
    for name, m in [("peak |q| >= 2", pk >= 2), ("flatten fired", ex_ > 0), ("fills >= 6", fills >= 6)]:
        print(f"\n{name}: {m.sum()} windows, {100 * m.mean():.0f}% of traded, P&L {100 * pnl[m].sum():+.0f}c (rest {100 * pnl[~m].sum():+.0f}c), win {100 * (pnl[m] > 0).mean():.0f}%")


if __name__ == "__main__":
    main()
