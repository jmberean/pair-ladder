"""Band A/B readout (Dec 9 evening, pre-registered): per arm, traded windows, per-window sd and
worst-10% mean at 60 traded windows per arm, mean per window at 120+. Windows unsettled at a run's
stop are scored from the recorded outcome (pilot_report.traded_windows).

    uv run python scripts/band_ab_readout.py --runs RUN [RUN ...] [--json PATH]
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import pilot_report as pr  # noqa: E402

HORIZON_S = 300


def arm_of(slug_rows: list[dict], fills: dict[str, list[dict]]) -> dict[str, str]:
    out = {}
    for r in slug_rows:
        fl = fills.get(r["slug"], [])
        ws = next((f.get("window_start") for f in fl if f.get("window_start")), None)
        if ws is not None:
            out[r["slug"]] = "B" if int(ws // HORIZON_S) % 2 == 1 else "A"
    return out


def stats(x: list[float]) -> dict:
    a = np.array(x, dtype=float)
    n = len(a)
    if n == 0:
        return {"n": 0}
    k = max(1, math.ceil(0.1 * n))
    srt = np.sort(a)
    boot = np.random.default_rng(7).choice(a, (4000, n)).mean(axis=1)
    return {"n": n, "mean_c": round(float(a.mean()) * 100, 2),
            "mean_ci_c": [round(float(np.quantile(boot, q)) * 100, 2) for q in (0.025, 0.975)],
            "sd_c": round(float(a.std(ddof=1)) * 100, 2) if n > 1 else None,
            "worst10_mean_c": round(float(srt[:k].mean()) * 100, 2),
            "win_share": round(float((a > 1e-9).mean()), 3),
            "total_usd": round(float(a.sum()), 2)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--runs", nargs="+", required=True)
    ap.add_argument("--root", default=str(ROOT / "data" / "live_us" / "live"))
    ap.add_argument("--json")
    a = ap.parse_args(argv)
    arms: dict[str, list[float]] = {"A": [], "B": []}
    unscored = 0
    for rid in a.runs:
        run = pr.load_run(Path(a.root), rid)
        tw = pr.traded_windows(run)
        fills: dict[str, list[dict]] = {}
        for r in run["streams"]["fills"]:
            if r.get("kind") == "fill":
                fills.setdefault(r["slug"], []).append(r)
        am = arm_of(tw["rows"], fills)
        for r in tw["rows"]:
            if r["pnl"] is None:
                unscored += 1
            elif r["slug"] in am:
                arms[am[r["slug"]]].append(r["pnl"])
    rep = {"runs": a.runs, "unscored": unscored, "A": stats(arms["A"]), "B": stats(arms["B"])}
    print(json.dumps(rep, indent=1))
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=1), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
