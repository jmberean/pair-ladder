"""W2-3: shadow markouts by distance of the quote from 50c, and in the cooldown gap.

The moneyness band (params.min_abs_moneyness 0.20) excludes the 50c zone, which is 31% of live
time. This tests it: shadow fills (all reasons pooled, then quoting-state only) bucketed by
|price - 0.5| of the shadow quote. Also prints the markouts of the 'none' tag (no quote placed,
the requote cooldown gap) against quoting seconds, since that gap is the uptime cost of
min_requote_ms. Anchors fair|k2 and fair|k3 are the closest to the live quote distance.
Window-clustered cluster-t (kpi.markout_table). Run:
  uv run python scripts/audit_r8/w2_c_markout_by_distance.py
"""

from __future__ import annotations

from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi

BUCKETS = [(0.0, 0.1, "|p-.5| <0.1 (50c)"), (0.1, 0.2, "0.1-0.2 (50c)"), (0.2, 0.3, "0.2-0.3 (band)"),
           (0.3, 0.4, "0.3-0.4 (band)"), (0.4, 0.51, "0.4+ (beyond)")]


def fmt(d: dict) -> str:
    if d.get("value") is None:
        return "-"
    return f"{d['value']:+.2f} [{d['lo']:+.1f},{d['hi']:+.1f}]" if d.get("lo") is not None else f"{d['value']:+.2f}"


def row(name: str, rs: list[dict], hours: float) -> str:
    t = kpi.markout_table(rs, by=None)
    ctr = sum(f["qty"] for f in rs)
    rate = "-" if hours <= 0 else f"{ctr / hours:.0f}"
    return (f"{name:<24}{len(rs):6d}{len({f['slug'] for f in rs}):5d}{ctr:9.1f}{rate:>8}  "
            f"{fmt(t['1']):>20}{fmt(t['5']):>20}{fmt(t['30']):>20}{fmt(t['settle']):>20}")


def main() -> None:
    secs: dict[str, float] = defaultdict(float)
    fills: list[dict] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        for r in C.decision_intervals(run["decisions"]):
            secs[C.reason_key(r)] += r["dt"]
        fills += C.shadow_fills(run)
    hdr = (f"{'bucket':<24}{'fills':>6}{'wins':>5}{'contr':>9}{'ctr/h':>8}  "
           f"{'1 s [95%]':>20}{'5 s':>20}{'30 s':>20}{'settle':>20}")
    q_h = secs.get("quoting", 0.0) / 3600.0
    for anchor in ["fair|k2|size 1", "fair|k3|size 1", "touch|k0|size 1"]:
        rows = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor]
        print(f"\n=== {anchor}: ALL reasons pooled, by distance of the quote from 50c")
        print(hdr)
        for lo, hi, name in BUCKETS:
            b = [f for f in rows if lo <= abs(f["price"] - 0.5) < hi]
            if b:
                print(row(name, b, sum(secs.values()) / 3600.0))
        print(f"--- same, quoting state only (quoting {q_h:.3f} h)")
        print(hdr)
        qrows = [f for f in rows if f["blocked"] == "quoting"]
        for lo, hi, name in BUCKETS:
            b = [f for f in qrows if lo <= abs(f["price"] - 0.5) < hi]
            if b:
                print(row(name, b, q_h))
    print("\n=== cooldown gap ('none' tag = no quote placed, no quote reason) vs quoting, anchor fair|k2 and touch|k0")
    gap_h = secs.get("no quote", 0.0) / 3600.0
    print(hdr)
    for anchor in ["fair|k2|size 1", "touch|k0|size 1"]:
        rows = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor]
        print(f"[{anchor}]")
        print(row("quoting", [f for f in rows if f["blocked"] == "quoting"], q_h))
        print(row("none (no-quote, all)", [f for f in rows if f["blocked"] == "none"], gap_h))
    print("\nCAVEAT: shadow fills are queue-model fills at the shadow's own price, not our orders; "
          "a fill is counted per episode. Intervals are window-clustered; most cells are noise at this n.")


if __name__ == "__main__":
    main()
