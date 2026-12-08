"""W2-2: counterfactual fills and markouts of the shadow ladder, by the reason we were not quoting.

Each shadow fill carries the blocking reason in force when its quote was placed (research.py).
Rates are contracts (sum of fill qty) per hour of that reason's time (decision rows, capped at 5 s),
so the shadow's requote episodes do not inflate them. Markouts are cents per contract, favourable
positive, window-clustered cluster-t (kpi.markout_table). Anchors: touch|k0 (the best quote, most
aggressive), fair|k2, fair|k3, reservation|k3 (about where the live quote sits, 2 to 3 ticks behind
the touch; see w2_c_quote_placement.py). Pooled over all runs (the shadow code did not change).
Run: uv run python scripts/audit_r8/w2_c_shadow_by_reason.py
"""

from __future__ import annotations

from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi

ANCHORS = ["touch|k0|size 1", "fair|k2|size 1", "fair|k3|size 1", "reservation|k3|size 1"]
SHOW = ["quoting", "outside moneyness band", "nowcast off near 50c, last 120 s", "halt:k3_nowcast",
        "warming up", "one-sided book", "no quote", "halt:k11_balance", "breaker", "halt:k9_reconciliation"]


def fmt(d: dict) -> str:
    if d.get("value") is None:
        return "-"
    lo, hi = d.get("lo"), d.get("hi")
    ci = "" if lo is None else f" [{lo:+.1f},{hi:+.1f}]"
    return f"{d['value']:+.2f}{ci}"


def line(name: str, rs: list[dict], hours: float) -> str:
    t = kpi.markout_table(rs, by=None)
    contracts = sum(f["qty"] for f in rs)
    rate = "-" if hours <= 0 else f"{contracts / hours:.0f}"
    return (f"{name:<34}{len(rs):6d}{len({f['slug'] for f in rs}):5d}{contracts:9.1f}{rate:>9}  "
            f"{fmt(t['1']):>20}{fmt(t['5']):>20}{fmt(t['30']):>20}{fmt(t['settle']):>22}")


HDR = (f"{'blocked reason':<34}{'fills':>6}{'wins':>5}{'contr':>9}{'ctr/h':>9}  "
       f"{'1 s  c [95%]':>20}{'5 s':>20}{'30 s':>20}{'settle':>22}")


def main() -> None:
    secs: dict[str, float] = defaultdict(float)
    fills: list[dict] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        for r in C.decision_intervals(run["decisions"]):
            secs[C.reason_key(r)] += r["dt"]
        fills += C.shadow_fills(run)
    for f in fills:
        f["anchor_key"] = f"{f['anchor']}|k{f['offset']}|size {f['size']:g}"
    total_h = sum(secs.values()) / 3600.0
    print(f"all shadow rows {len(fills)}; total decision time {total_h:.3f} h over {len(C.run_ids())} runs")
    for anchor in ANCHORS:
        rows = [f for f in fills if f["anchor_key"] == anchor]
        print(f"\n=== anchor {anchor}")
        print(HDR)
        print(line("ALL reasons (pooled)", rows, total_h))
        by = defaultdict(list)
        for f in rows:
            by[f["blocked"]].append(f)
        for reason in SHOW:
            if by.get(reason):
                h = secs.get(reason, 0.0) / 3600.0
                print(line(reason, by[reason], h))
        rest = [f for f in rows if f["blocked"] not in SHOW]
        if rest:
            print(line("other reasons (pooled)", rest, 0.0))
    print("\nTime by reason (decision rows, capped 5 s):")
    for k in sorted(secs, key=lambda k: -secs[k])[:14]:
        print(f"  {k:<40} {secs[k] / 3600.0:7.3f} h")
    print("\nCAVEAT: cluster-t intervals, window = unit; ctr/h uses all time incl. the reason's own time.")


if __name__ == "__main__":
    main()
