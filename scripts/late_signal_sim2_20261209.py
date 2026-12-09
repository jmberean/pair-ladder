# ruff: noqa: E501
"""Late signal: the fast feeds trail the book by ~250 ms, which is our recorded feeds shifted ~500 to
750 ms early. Rerun at the lead the controls support: Coinbase Exchange vs our Advanced Trade feed (the
sim nowcast source) ~200 to 300 ms. model_weight 0 / 0.25 x lead 0 / 250 / 350 ms, per day.
Live posture otherwise (band exception, T-90 flatten, fee 0.11). With weight > 0 the
spot cancel-first rule is off (sim.py: it only runs when quotes centre on mid)."""
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import LatencyModel  # noqa: E402

FEE11 = {"api_taker_theta": 0.11, "taker_rebate": 0.0}
LATS = [(w, ms) for w in (0.0, 0.25) for ms in (0, 250, 350)]
for w, ms in LATS:
    sw.VARIANTS[f"w{w}_lead{ms}"] = ({**FEE11, "model_weight": w},
                                     {"reduce_outside_band": True, "flatten_at_s": 90.0,
                                      "latency": LatencyModel(spot_lead_ms=ms, index_lag_ms=-ms)})
DAYS = ["2026-12-06", "2026-12-07", "2026-12-08"]


def job(a):
    return sw.run_one(*a, None)


if __name__ == "__main__":
    names = [f"w{w}_lead{ms}" for w, ms in LATS]
    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(job, [(d, v) for d in DAYS for v in names]))
    R = {(r["day"], r["variant"]): {w["slug"]: w for w in r["per_window"]} for r in res}
    rng = np.random.default_rng(12)
    base = "w0.0_lead0"
    common = [(d, s) for d in DAYS for s in R[(d, base)] if all(s in R[(d, v)] for v in names)]
    print(f"windows {len(common)}")
    for v in names:
        p = np.array([R[(d, v)][s]["pnl"] for d, s in common])
        f = sum(R[(d, v)][s]["fills"] for d, s in common)
        b = np.array([R[(d, base)][s]["pnl"] for d, s in common])
        diff = p - b
        bs = [diff[rng.integers(0, len(diff), len(diff))].mean() for _ in range(4000)]
        print(f"{v}: mean {p.mean()*100:+.2f}c/window sd ${p.std():.2f} worst ${p.min():.2f} "
              f"P(<-$1) {np.mean(p < -1):.3f} fills/win {f/len(common):.2f} | vs live (w0, no lead) {diff.mean()*100:+.2f}c "
              f"[{np.percentile(bs, 2.5)*100:+.2f}, {np.percentile(bs, 97.5)*100:+.2f}]")
        days = np.array([d for d, _ in common])
        tr = np.array([R[(d, v)][s]["fills"] > 0 for d, s in common])
        print("    per day vs live: " + "  ".join(f"{d[5:]} {diff[days == d].mean()*100:+.2f}c" for d in DAYS)
              + f" | win% traded {100*np.mean(p[tr] > 0):.1f}")
