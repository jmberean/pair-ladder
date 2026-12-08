"""W2-5: start-of-window and start-of-run costs.

(a) 'too early in window' (min_seconds_after_open 3 s, params.py:31 area): shadow markouts by
    seconds after the window opened, all states pooled, to test whether the block is protective.
(b) Warm-up at run start: 'warming up: volatility (n/30)' and 'nowcast residuals' seconds per run,
    and the seconds from run start to the first quoting row (sigma_min_obs 30, params.py).
(c) venue checks (GTD and convention, venues/pm_us/venue_checks.py) seconds per run.
Run: uv run python scripts/audit_r8/w2_c_open_and_startup.py
"""

from __future__ import annotations

from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi

OPEN_BINS = [(0, 3, "0-3 s (too early)"), (3, 10, "3-10 s"), (10, 30, "10-30 s"), (30, 60, "30-60 s"),
             (60, 1e9, ">60 s")]


def fmt(d: dict) -> str:
    if d.get("value") is None:
        return "-"
    return f"{d['value']:+.2f} [{d['lo']:+.1f},{d['hi']:+.1f}]" if d.get("lo") is not None else f"{d['value']:+.2f}"


def main() -> None:
    fills = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        fills += C.shadow_fills(run)
    print("(a) shadow markouts by seconds since the window opened (window = slug end - 300 s), all states")
    print(f"{'bin':<20}{'anchor':<20}{'fills':>7}{'wins':>6}  {'1 s':>20}{'5 s':>20}{'30 s':>20}")
    for anchor in ["touch|k0|size 1", "fair|k2|size 1"]:
        pool = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor]
        for lo, hi, name in OPEN_BINS:
            b = [f for f in pool if lo <= f["t"] - (f["end"] - 300.0) < hi]
            if not b:
                continue
            t = kpi.markout_table(b, by=None)
            print(f"{name:<20}{anchor:<20}{len(b):7d}{len({f['slug'] for f in b}):6d}  "
                  f"{fmt(t['1']):>20}{fmt(t['5']):>20}{fmt(t['30']):>20}")

    print("\n(b) and (c): startup seconds per run (decision rows)")
    print(f"{'run':<22}{'live s':>8}{'vol warm':>10}{'nowcast warm':>14}{'venue chk':>11}{'dead-man':>10}"
          f"{'first quote s':>15}")
    for rid in C.run_ids():
        run = C.load_run(rid)
        ivs = C.decision_intervals(run["decisions"])
        vol = nc = chk = dm = 0.0
        for r in ivs:
            k = r.get("reason") or ""
            if k.startswith("warming up: volatility"):
                vol += r["dt"]
            elif k.startswith("warming up: nowcast"):
                nc += r["dt"]
            elif k.startswith("venue checks"):
                chk += r["dt"]
            elif k.startswith("dead-man"):
                dm += r["dt"]
        first_q = next((r["t"] - ivs[0]["t"] for r in ivs if r.get("quoting")), None)
        t0 = ivs[0]["t"] if ivs else 0.0
        print(f"{rid:<22}{run['report'].get('live_s', 0):8.0f}{vol:10.1f}{nc:14.1f}{chk:11.1f}{dm:10.1f}"
              f"{'-' if first_q is None else f'{first_q:.0f}':>15}")
    print("\nCAVEAT: 'first quote s' is measured from the first decision row, not from run start;"
          " warm-up that began before a window opened is not a loss unless a window was open.")


if __name__ == "__main__":
    main()
