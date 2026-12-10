"""Band A/B difference (arm B minus arm A, per traded window) with iid and run-block bootstraps,
and per-run arm means. Usage: uv run python scripts/band_ab_diff.py RUN [RUN ...]"""
import sys
from pathlib import Path

import numpy as np

sys.path.insert(0, "scripts"); sys.path.insert(0, ".")
import pilot_report as pr
from band_ab_readout import arm_of

runs = sys.argv[1:]
rows = []
for rid in runs:
    run = pr.load_run(Path("data/live_us/live"), rid)
    tw = pr.traded_windows(run)
    fills = {}
    for r in run["streams"]["fills"]:
        if r.get("kind") == "fill":
            fills.setdefault(r["slug"], []).append(r)
    am = arm_of(tw["rows"], fills)
    for r in tw["rows"]:
        if r["pnl"] is not None and r["slug"] in am:
            ws = int(r["slug"].rsplit("-", 1)[-1]) if r["slug"].rsplit("-",1)[-1].isdigit() else None
            rows.append((rid, am[r["slug"]], r["pnl"], r["slug"]))
rng = np.random.default_rng(11)
A = np.array([p for _, a, p, _ in rows if a == "A"]); B = np.array([p for _, a, p, _ in rows if a == "B"])
d = B.mean() - A.mean()
boot = [rng.choice(B, B.size).mean() - rng.choice(A, A.size).mean() for _ in range(5000)]
print(f"diff B-A {d*100:.2f}c  iid CI [{np.quantile(boot,.025)*100:.2f}, {np.quantile(boot,.975)*100:.2f}]")
# block bootstrap: resample runs (2 h blocks)
by = {rid: ([p for r2, a, p, _ in rows if r2 == rid and a == "A"], [p for r2, a, p, _ in rows if r2 == rid and a == "B"]) for rid in runs}
bb = []
for _ in range(5000):
    pick = rng.choice(runs, len(runs))
    a = sum((by[r][0] for r in pick), []); b = sum((by[r][1] for r in pick), [])
    bb.append(np.mean(b) - np.mean(a))
print(f"run-block CI [{np.quantile(bb,.025)*100:.2f}, {np.quantile(bb,.975)*100:.2f}]")
for rid in runs:
    a, b = by[rid]
    print(rid, f"A n{len(a)} {np.mean(a)*100:+.1f}c  B n{len(b)} {np.mean(b)*100:+.1f}c")
# B without its worst window, A without worst
print("B mean ex worst", np.sort(B)[1:].mean()*100, "A ex worst", np.sort(A)[1:].mean()*100)
print("B worst 3", np.sort(B)[:3]*100, "A worst 3", np.sort(A)[:3]*100)
