# ruff: noqa: E501
"""Sim vs live on the same windows (Dec 9 trading day): is the faithful sim too harsh?

Live: every `window_result` in data/live_us/live/events_*.jsonl (slug, fills, pnl in USD), with
its run id. Sim: the bench's base posture (current [live], operational parity, our taker fee)
on the same day, per window. Paired on slug; only windows live traded (fills > 0) are compared,
since a window live skipped for a halt or a run boundary says nothing about the sim. Reported
per run (the posture changed between runs) and pooled, in cents a window.

  uv run python scripts/sim_live_calib_20261209.py [--day 2026-12-09] [--variant band]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import room_bench as rb  # noqa: E402

VARIANTS = {"base": ({}, {}),
            "band": ({"min_abs_moneyness": 0.28, "max_abs_moneyness": 0.44}, {})}


def live_windows() -> dict[str, dict]:
    out = {}
    for f in sorted((ROOT / "data/live_us/live").glob("events_*.jsonl")):
        for ln in f.open():
            if '"window_result"' not in ln:
                continue
            d = json.loads(ln)
            if d.get("kind") == "window_result":
                out[d["slug"]] = {"run": d.get("run", "?"), "fills": d.get("fills", 0), "pnl": 100 * d["pnl"]}
    return out


def boot(x: np.ndarray, rng, n: int = 4000) -> tuple[float, float]:
    if len(x) < 2:
        return float("nan"), float("nan")
    m = rng.choice(x, size=(n, len(x))).mean(1)
    return float(np.percentile(m, 2.5)), float(np.percentile(m, 97.5))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="2026-12-09")
    ap.add_argument("--variant", default="base", choices=sorted(VARIANTS))
    ap.add_argument("--base-config", default="{}", help="JSON BacktestConfig overrides")
    a = ap.parse_args()
    pv, cv = VARIANTS[a.variant]
    cv = {**rb.BENCH_BASE_CONFIG, **json.loads(a.base_config), **cv}
    r = rb.run_job((a.day, a.variant, pv, cv))
    sim = {s: {"pnl": 100 * p, "fills": f} for s, (p, f) in r["w"].items()}
    live = live_windows()
    rows = [(s, live[s], sim[s]) for s in sim if s in live and live[s]["fills"] > 0]
    by_run = defaultdict(list)
    for row in rows:
        by_run[row[1]["run"]].append(row)
    rng = np.random.default_rng(7)
    print(f"# Sim vs live, {a.day} trading day, sim variant {a.variant}, config {cv}\n")
    print(f"sim windows {len(sim)}, live windows {len(live)}, both (live traded) {len(rows)}\n")
    print("| run | n | live mean c | sim mean c | diff (live-sim) c [95%] | live win % | sim win % | sim traded % | live fills | sim fills | corr |")
    print("|---|---|---|---|---|---|---|---|---|---|---|")
    for run, rs in sorted(by_run.items()) + [("ALL", rows)]:
        lv = np.array([x[1]["pnl"] for x in rs])
        sv = np.array([x[2]["pnl"] for x in rs])
        st = np.array([x[2]["fills"] > 0 for x in rs])
        lo, hi = boot(lv - sv, rng)
        corr = float(np.corrcoef(lv, sv)[0, 1]) if len(rs) > 2 and sv.std() > 0 else float("nan")
        sim_win = 100 * (sv[st] > 0).mean() if st.any() else float("nan")
        print(f"| {run} | {len(rs)} | {lv.mean():+.2f} | {sv.mean():+.2f} | {(lv - sv).mean():+.2f} [{lo:+.2f}, {hi:+.2f}] | "
              f"{100 * (lv > 0).mean():.0f} | {sim_win:.0f} | {100 * st.mean():.0f} | "
              f"{np.mean([x[1]['fills'] for x in rs]):.1f} | {np.mean([x[2]['fills'] for x in rs]):.1f} | {corr:+.2f} |")
    # where the gap comes from: the windows with the largest live - sim difference
    rows.sort(key=lambda x: x[1]["pnl"] - x[2]["pnl"])
    print("\nLargest sim-worse-than-live windows (slug, live c, sim c, live fills, sim fills):")
    for s, lw, sw in rows[-8:][::-1]:
        print(f"  {s}  {lw['pnl']:+.1f}  {sw['pnl']:+.1f}  {lw['fills']}  {sw['fills']}")
    print("Largest sim-better-than-live windows:")
    for s, lw, sw in rows[:5]:
        print(f"  {s}  {lw['pnl']:+.1f}  {sw['pnl']:+.1f}  {lw['fills']}  {sw['fills']}")


if __name__ == "__main__":
    main()
