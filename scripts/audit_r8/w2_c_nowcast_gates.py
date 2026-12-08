"""W2-4: the nowcast gates: s_e limit (0.5 bp), last-3 residual (1 bp), K3 kill (2 bp).

(a) How often each gate is closed: share of decision time by s_e bin, and the share of quoting
    rows where nowcast_ok is false (then h is widened by |delta| x s_e, fair.py / quoter.py).
(b) K3 trips from the events files: count, residual at trip, length of each trip (3 prints).
(c) Do large residuals predict adverse shadow fills? Each shadow fill is joined to the decision
    row just before it (same run) to get its last residual |e| and s_e. Markouts by |e| bin and
    by s_e bin, for touch|k0 and fair|k2 quotes, quoting state and all states.
Run: uv run python scripts/audit_r8/w2_c_nowcast_gates.py
"""

from __future__ import annotations

import bisect
from collections import defaultdict

import w2_c_common as C
from strategy.live import kpi

E_BINS = [(0.0, 1.0, "|e| <1"), (1.0, 2.0, "1-2"), (2.0, 3.0, "2-3"), (3.0, 99.0, ">=3")]
S_BINS = [(0.0, 0.5, "s_e <0.5"), (0.5, 0.7, "0.5-0.7"), (0.7, 1.0, "0.7-1.0"), (1.0, 99.0, ">=1.0")]


def fmt(d: dict) -> str:
    if d.get("value") is None:
        return "-"
    return f"{d['value']:+.2f} [{d['lo']:+.1f},{d['hi']:+.1f}]" if d.get("lo") is not None else f"{d['value']:+.2f}"


def main() -> None:
    s_time: dict[str, float] = defaultdict(float)   # s_e bin -> seconds
    quoting_rows = 0
    quoting_widened = 0
    all_time = 0.0
    trips = defaultdict(list)
    fills: list[dict] = []
    for rid in C.run_ids():
        run = C.load_run(rid)
        ivs = C.decision_intervals(run["decisions"])
        for r in ivs:
            all_time += r["dt"]
            se = r.get("s_e_bp")
            if se is None:
                s_time["warm-up (no s_e)"] += r["dt"]
            else:
                b = next(n for lo, hi, n in S_BINS if lo <= se < hi)
                s_time[b] += r["dt"]
            if r.get("quoting"):
                quoting_rows += 1
                if se is None or se >= 0.5:
                    quoting_widened += 1
        for e in run["events"]:
            if e.get("kind") == "kill_switch" and e.get("name") == "k3_nowcast":
                trips[rid].append((e["t"], e.get("state"), e.get("reason")))
        # join shadow fills to the decision row before each fill
        ts = [r["t"] for r in ivs]
        for f in C.shadow_fills(run):
            i = bisect.bisect_right(ts, f["t"]) - 1
            if i < 0 or f["t"] - ts[i] > 1.0:
                continue
            d = ivs[i]
            res = d.get("nowcast_resid_bp") or []
            e_abs = abs(res[-1]) if res else None
            fills.append({**f, "e_abs": e_abs, "s_e": d.get("s_e_bp"), "reason_at_row": C.reason_key(d),
                          "quoting_row": bool(d.get("quoting"))})

    print("(a) decision time by s_e bin (limit 0.5 bp):")
    for k, v in sorted(s_time.items(), key=lambda x: -x[1]):
        print(f"   {k:<20} {v:8.1f} s  {100 * v / all_time:5.1f}%")
    print(f"   quoting rows with nowcast_ok false (s_e >= 0.5 or no s_e): {quoting_widened} of {quoting_rows} "
          f"({100 * quoting_widened / max(quoting_rows, 1):.1f}%)")
    se_vals = sorted(r["s_e_bp"] for rid in C.run_ids() for r in C.load_run(rid)["decisions"]
                     if r.get("s_e_bp") is not None)
    if se_vals:
        n = len(se_vals)
        print(f"   s_e over decision rows: p10 {se_vals[n // 10]:.3f} p50 {se_vals[n // 2]:.3f} "
              f"p90 {se_vals[9 * n // 10]:.3f} bp (n {n} rows)")

    print("\n(b) K3 trips (events), per run: count, residual at trip, trip length (3 prints)")
    tot_trips = 0
    for rid, ev in trips.items():
        tripped = [e for e in ev if e[1] == "tripped"]
        cleared = [e for e in ev if e[1] == "cleared"]
        tot_trips += len(tripped)
        mags = []
        for e in tripped:
            try:
                mags.append(float(e[2].split("residual")[1].split("bp")[0]))
            except (IndexError, ValueError):
                pass
        lens = []
        for t_on in tripped:
            nxt = next((c for c in cleared if c[0] > t_on[0]), None)
            if nxt is not None:
                lens.append(nxt[0] - t_on[0])
        mx = max(mags) if mags else None
        print(f"   {rid}: trips {len(tripped)}, residual at trip p50 {sorted(mags)[len(mags) // 2] if mags else '-'} "
              f"max {mx}, trip length median {sorted(lens)[len(lens) // 2] if lens else '-':.2f} s" if mags else
              f"   {rid}: 0 trips")
    print(f"   total K3 trips {tot_trips} (events are logged on state change; seconds are in w2_c_uptime_by_reason)")

    print(f"\n(c) shadow markouts by |last residual| (n shadow fills {len(fills)}, joined within 1 s)")
    hdr = f"{'bin':<12}{'fills':>7}{'wins':>6}  {'1 s':>20}{'5 s':>20}{'30 s':>20}{'settle':>20}"
    for anchor in ["touch|k0|size 1", "fair|k2|size 1"]:
        for state in ["all states", "quoting state"]:
            pool = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == anchor
                    and f["e_abs"] is not None and (state == "all states" or f["blocked"] == "quoting")]
            print(f"\n[{anchor}, {state}]")
            print(hdr)
            for lo, hi, name in E_BINS:
                b = [f for f in pool if lo <= f["e_abs"] < hi]
                if not b:
                    continue
                t = kpi.markout_table(b, by=None)
                print(f"{name:<12}{len(b):7d}{len({f['slug'] for f in b}):6d}  {fmt(t['1']):>20}{fmt(t['5']):>20}"
                      f"{fmt(t['30']):>20}{fmt(t['settle']):>20}")
    print("\n(d) shadow markouts by s_e bin, touch|k0 quoting state (s_e from the row before the fill)")
    pool = [f for f in fills if f"{f['anchor']}|k{f['offset']}|size {f['size']:g}" == "touch|k0|size 1"
            and f["s_e"] is not None and f["blocked"] == "quoting"]
    print(hdr)
    for lo, hi, name in S_BINS:
        b = [f for f in pool if lo <= f["s_e"] < hi]
        if b:
            t = kpi.markout_table(b, by=None)
            print(f"{name:<12}{len(b):7d}{len({f['slug'] for f in b}):6d}  {fmt(t['1']):>20}{fmt(t['5']):>20}"
                  f"{fmt(t['30']):>20}{fmt(t['settle']):>20}")
    print("\nCAVEAT: the residual is the last of the 1 s prints; a shadow fill's row can be up to 1 s old.")


if __name__ == "__main__":
    main()
