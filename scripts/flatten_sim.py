# ruff: noqa: E501
"""Band exception + flatten at T-x, run inside the sim (taker order walks the recorded book with
order latency and the taker fee), Dec 6 to 8. Fee cases: 0.11 unrebated (what we were charged on
Dec 7) and the venue's API rate 0.0695 with the 70% rebate."""
import sys
from concurrent.futures import ProcessPoolExecutor

import numpy as np

sys.path.insert(0, "scripts")
import sim_sweep_20261208 as sw  # noqa: E402

FEE11 = {"api_taker_theta": 0.11, "taker_rebate": 0.0}
for x in (120, 90, 60):
    sw.VARIANTS[f"rob_flat{x}_fee11"] = (FEE11, {"reduce_outside_band": True, "flatten_at_s": float(x)})
    sw.VARIANTS[f"rob_flat{x}_api"] = ({}, {"reduce_outside_band": True, "flatten_at_s": float(x)})
DAYS = ["2026-12-06", "2026-12-07", "2026-12-08"]


def job(a):
    return sw.run_one(*a, None)


if __name__ == "__main__":
    names = ["live", "reduce_outside_band"] + [f"rob_flat{x}_{f}" for x in (120, 90, 60) for f in ("fee11", "api")]
    with ProcessPoolExecutor(4) as ex:
        res = list(ex.map(job, [(d, v) for d in DAYS for v in names]))
    R = {(r["day"], r["variant"]): {w["slug"]: w for w in r["per_window"]} for r in res}
    rng = np.random.default_rng(12)
    for base in ("live", "reduce_outside_band"):
        print(f"\n=== vs {base}")
        for v in names:
            if v == base:
                continue
            for d in DAYS + ["all"]:
                dd = DAYS if d == "all" else [d]
                rows = [(R[(x, base)][s], R[(x, v)][s]) for x in dd for s in R[(x, base)] if s in R[(x, v)]]
                b = np.array([r[0]["pnl"] for r in rows])
                a = np.array([r[1]["pnl"] for r in rows])
                diff = a - b
                m = rng.choice(diff, (20000, diff.size)).mean(1)
                ex_ = sum(r[1]["exits"] for r in rows)
                fees = sum(r[1]["exit_fees"] for r in rows)
                if d == "all" or base == "reduce_outside_band":
                    print(f"{v:22s} {d:10s} n {diff.size:3d} paired {diff.mean()*100:+5.1f}c [{np.percentile(m,2.5)*100:+.1f}, {np.percentile(m,97.5)*100:+.1f}] "
                          f"mean {a.mean()*100:+.1f}c sd {b.std():.2f}->{a.std():.2f} worst {b.min():+.2f}->{a.min():+.2f} P(<-1) {np.mean(b<-1):.3f}->{np.mean(a<-1):.3f} exits {ex_} fees ${fees:.2f}")
