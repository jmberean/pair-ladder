"""W2-8: the moneyness band and one-sided books as time budgets, and two-sided coverage.

(a) Venue mid (both sides present) by bucket: the band (0.1-0.3 or 0.7-0.9 mid, i.e. |m-0.5| in
    [0.2, 0.4]) against the 50c zone, beyond the band, and one-sided books. Seconds, share of live.
(b) In-band seconds by the reason the app gave (time budget of the band).
(c) One-sided books by the price of the side present: are they inside the band? (They are at the
    extremes: bid-only at >= 0.90 or ask-only at <= 0.10, so the band would exclude them anyway.)
(d) Wanted-side coverage: while a side is wanted, is it resting? Quoting-state rows and no-quote rows.
    The uptime KPI counts any resting order, so one resting side is uptime.
(e) Shadow markouts for quotes priced in band (|p - 0.5| in [0.2, 0.4]) by the reason in force,
    touch|k0 and fair|k2, to test the nowcast-off gate (params.py late_window_s, nowcast) in band.
Run: uv run python scripts/audit_r8/w2_c_band_budget.py
"""

from __future__ import annotations

from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi


def mid_of(v: dict | None) -> float | None:
    if not v or v.get("bid") is None or v.get("ask") is None:
        return None
    return (v["bid"] + v["ask"]) / 2


def in_band(m: float) -> bool:
    return 0.1 <= m <= 0.3 or 0.7 <= m <= 0.9


def main() -> None:
    tot = 0.0
    mb: dict[str, float] = defaultdict(float)
    inb: dict[str, float] = defaultdict(float)
    one: dict[str, float] = defaultdict(float)
    wanted_s = defaultdict(float)
    quoting_both = 0.0
    quoting_one_side_absent = 0.0
    nq_both_wanted = 0.0
    fills: list[dict] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        ivs = C.decision_intervals(run["decisions"])
        for r in ivs:
            tot += r["dt"]
            m = mid_of(r.get("venue"))
            k = C.reason_key(r)
            if m is None:
                mb["one-sided book"] += r["dt"]
                v = r.get("venue") or {}
                if v.get("ask") is None and v.get("bid") is not None:
                    one[f"bid only, bid {'>=0.90' if v['bid'] >= 0.9 else '<0.90'}"] += r["dt"]
                elif v.get("bid") is None and v.get("ask") is not None:
                    one[f"ask only, ask {'<=0.10' if v['ask'] <= 0.1 else '>0.10'}"] += r["dt"]
                else:
                    one["both missing / no venue"] += r["dt"]
            else:
                d = abs(m - 0.5)
                b = ("beyond band (mid <0.1 or >0.9)" if d >= 0.4 else "band 0.3-0.4 from 50c" if d >= 0.3
                     else "band 0.2-0.3 from 50c" if d >= 0.2 else "50c zone (mid 0.3-0.7)")
                mb[b] += r["dt"]
                if in_band(m):
                    inb[k] += r["dt"]
            wsides = {s for s, _, _ in r["wants"]}
            osides = {s for s, _, _ in r["own"]}
            for s in wsides:
                wanted_s["wanted side-seconds"] += r["dt"]
                if s not in osides:
                    wanted_s["wanted but not resting"] += r["dt"]
            if r.get("quoting") and wsides == {"bid", "ask"}:
                quoting_both += r["dt"]
                if not {"bid", "ask"} <= osides:
                    quoting_one_side_absent += r["dt"]
            if not r.get("quoting") and wsides == {"bid", "ask"}:
                nq_both_wanted += r["dt"]
        fills += C.shadow_fills(run)

    print(f"(a) venue-mid time budget, total {tot:.0f} s over {len(C.run_ids())} runs")
    for k, v in sorted(mb.items(), key=lambda x: -x[1]):
        print(f"   {k:<36}{v:8.0f} s {100 * v / tot:6.1f}%")
    print(f"   {'one-sided book':<36}{mb['one-sided book']:8.0f} s {100 * mb['one-sided book'] / tot:6.1f}%")
    print("   one-sided books by the side present:")
    for k, v in sorted(one.items(), key=lambda x: -x[1]):
        print(f"      {k:<34}{v:8.0f} s {100 * v / tot:6.1f}%")
    ib = sum(inb.values())
    print(f"\n(b) in-band time (venue mid 0.1-0.3 or 0.7-0.9): {ib:.0f} s = {100 * ib / tot:.1f}% of live")
    for k, v in sorted(inb.items(), key=lambda x: -x[1]):
        print(f"   {k:<40}{v:8.0f} s {100 * v / ib:6.1f}% of in-band")
    print("\n(d) wanted-side coverage (decision rows; wants vs own resting orders)")
    ws = wanted_s["wanted side-seconds"]
    print(f"   wanted side-seconds in quoting and no-quote rows: {ws:.0f} s; wanted but not resting: "
          f"{wanted_s['wanted but not resting']:.0f} s = {100 * wanted_s['wanted but not resting'] / max(ws, 1):.1f}%")
    print(f"   two-sided rows while quoting: {quoting_both:.0f} s, of which one side absent: "
          f"{quoting_one_side_absent:.0f} s = {100 * quoting_one_side_absent / max(quoting_both, 1):.1f}%")
    print(f"   both sides wanted but nothing resting (no-quote rows): {nq_both_wanted:.0f} s")

    print("\n(e) shadow markouts for in-band-priced quotes (|p-0.5| in [0.2,0.4]) by the reason in force")
    hdr = f"{'reason':<34}{'fills':>6}{'wins':>5}  {'1 s':>20}{'5 s':>20}{'30 s':>20}{'settle':>20}"
    for anchor in ["touch|k0|size 1", "fair|k2|size 1"]:
        print(f"[{anchor}]")
        print(hdr)
        pool = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor
                and 0.2 <= abs(f["price"] - 0.5) < 0.4]
        by: dict[str, list] = defaultdict(list)
        for f in pool:
            by[f["blocked"]].append(f)
        for reason in ["quoting", "nowcast off near 50c, last 120 s", "halt:k3_nowcast", "warming up",
                       "outside moneyness band", "none", "delta/latency rule", "halt:k11_balance", "breaker"]:
            rs = by.get(reason)
            if not rs:
                continue
            t = kpi.markout_table(rs, by=None)

            def f_(d: dict) -> str:
                if d.get("value") is None:
                    return "-"
                return f"{d['value']:+.2f} [{d['lo']:+.1f},{d['hi']:+.1f}]" if d.get("lo") is not None else f"{d['value']:+.2f}"
            print(f"{reason:<34}{len(rs):6d}{len({f['slug'] for f in rs}):5d}  {f_(t['1']):>20}{f_(t['5']):>20}"
                  f"{f_(t['30']):>20}{f_(t['settle']):>20}")
    print("\nCAVEAT: 'none' is the no-quote tag (cooldown gaps and wanted-but-not-placed). Intervals are window-"
          "clustered cluster-t; cells with few windows are descriptive only.")


if __name__ == "__main__":
    main()
