# ruff: noqa: E501
"""Information ceiling: live posture (band exception + flatten at T-90, fee 0.11) with our outside
prices (Coinbase spot and the BRTI index) delivered 0, 0.5, 1 and 1.5 s early, i.e. foresight of
the gap by which the venue book leads our feeds. Order/cancel latency stays 150 ms."""
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import LatencyModel  # noqa: E402

FEE11 = {"api_taker_theta": 0.11, "taker_rebate": 0.0}
LATS = (0, 500, 1000, 1500)
for ms in LATS:
    sw.VARIANTS[f"lead{ms}"] = (FEE11, {"reduce_outside_band": True, "flatten_at_s": 90.0,
                                     "latency": LatencyModel(spot_lead_ms=ms, index_lag_ms=-ms)})
DAYS = ["2026-12-06", "2026-12-07", "2026-12-08"]


def job(a):
    return sw.run_one(*a, None)


if __name__ == "__main__":
    names = [f"lead{ms}" for ms in LATS]
    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(job, [(d, v) for d in DAYS for v in names]))
    R = {(r["day"], r["variant"]): {w["slug"]: w for w in r["per_window"]} for r in res}
    rng = np.random.default_rng(12)
    base = "lead0"
    common = [(d, s) for d in DAYS for s in R[(d, base)] if all(s in R[(d, v)] for v in names)]
    print(f"windows {len(common)}")
    for v in names:
        p = np.array([R[(d, v)][s]["pnl"] for d, s in common])
        f = sum(R[(d, v)][s]["fills"] for d, s in common)
        b = np.array([R[(d, base)][s]["pnl"] for d, s in common])
        diff = p - b
        bs = [diff[rng.integers(0, len(diff), len(diff))].mean() for _ in range(4000)]
        print(f"{v}: mean {p.mean()*100:+.2f}c/window sd ${p.std():.2f} worst ${p.min():.2f} "
              f"P(<-$1) {np.mean(p < -1):.3f} fills/win {f/len(common):.2f} | vs no lead {diff.mean()*100:+.2f}c "
              f"[{np.percentile(bs, 2.5)*100:+.2f}, {np.percentile(bs, 97.5)*100:+.2f}]")
