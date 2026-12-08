"""W2 Audit Part 5: Nowcast/K3/s_e slicing, per-regime shadow curves, and 85164 breakdown."""

from __future__ import annotations

import bisect
import json
import sys
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.live import kpi  # noqa: E402

LIVE_DIR = ROOT / "data" / "live_us" / "live"


def classify_regime(p: dict) -> str:
    if p.get("theta", 0.5) < 1.0:
        return "R0_theta0.5"
    if not p.get("band_hysteresis"):
        return "R1_theta1.5_no_hyst"
    if not p.get("inv_gamma"):
        return "R2_hyst_no_gamma"
    ab = dict(p.get("ab") or [])
    if p.get("trend_guard_c"):
        return "R4_trend_base3c"
    if "trend_guard_c" in ab:
        return "R5_trend_ab_only"
    return "R3_gamma_gtd30"


def fmt_ci(d: dict) -> str:
    v = d.get("value")
    if v is None:
        return "-"
    lo, hi = d.get("lo"), d.get("hi")
    n_c = d.get("n_clusters")
    if lo is None:
        return f"{v:+.2f}c (n_w={n_c})"
    return f"{v:+.2f}c [{lo:+.2f}, {hi:+.2f}] (n_w={n_c})"


def summarize(rows: list[dict], horizons: tuple[str, ...] = ("5", "30", "settle")) -> str:
    qty = sum(r["qty"] for r in rows)
    parts = [f"fills={len(rows):4d} qty={qty:6.1f}"]
    for h in horizons:
        sub = [(r["slug"], r["qty"] * r["marks"][h], r["qty"]) for r in rows if r["marks"].get(h) is not None]
        parts.append(f"{h}:{fmt_ci(kpi.ratio_ci(sub))}" if sub else f"{h}:-")
    return " | ".join(parts)


def main() -> None:
    manifests = {
        p.stem.removeprefix("manifest_"): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(LIVE_DIR.glob("manifest_*.json"))
    }
    dec_by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob("decisions_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("run"):
                        dec_by_run[r["run"]].append(r)

    shadows_by_run: dict[str, list[dict]] = defaultdict(list)
    shadow_marks: dict[str, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for p in sorted(LIVE_DIR.glob("shadow_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    rid = r.get("run")
                    if not rid:
                        continue
                    if r.get("kind") == "shadow_fill":
                        shadows_by_run[rid].append(r)
                    elif r.get("kind") == "mark":
                        shadow_marks[rid][r["id"]][r["h"]] = r["cents"]

    ev_by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob("events_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("run"):
                        ev_by_run[r["run"]].append(r)

    # Enrich shadows with decision state at fill time
    post_r0_shadows = []
    se_when_quoting = []
    se_all = []
    resid_all = []
    widen_bp_vals = []
    k3_trip_mags = []

    for rid, man in sorted(manifests.items()):
        p = man.get("params", {})
        reg = classify_regime(p)
        if reg == "R0_theta0.5":
            continue
        for e in ev_by_run.get(rid, []):
            if e.get("kind") == "kill_switch" and e.get("name") == "k3_nowcast" and e.get("state") == "tripped":
                # Parse residual from reason: "nowcast residual 2.15 bp, limit 2 bp"
                rs = str(e.get("reason", ""))
                try:
                    val = float(rs.split("residual")[1].split("bp")[0].strip())
                    k3_trip_mags.append(val)
                except Exception:
                    pass

        drows = sorted(dec_by_run.get(rid, []), key=lambda x: x["t"])
        dts = [x["t"] for x in drows]
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            se = a.get("s_e_bp")
            res = a.get("nowcast_resid_bp")
            if se is not None:
                se_all.append((dt, se))
                if a.get("key") == "quoting":
                    se_when_quoting.append((dt, se))
            if res:
                resid_all.append((dt, abs(res[-1])))

        m = shadow_marks[rid]
        for s in shadows_by_run.get(rid, []):
            s["marks"] = m.get(s["sid"], {})
            s["regime"] = reg
            idx = bisect.bisect_right(dts, s["t"]) - 1
            if idx >= 0 and drows[idx]["slug"] == s["slug"] and (s["t"] - dts[idx]) <= 5.0:
                dr = drows[idx]
                dk = dr.get("key") or "other"
                if dk.startswith("feed healthy"):
                    dk = "k1_feed_healthy_wait"
                elif dk.startswith("venue book") or dk == "no venue book":
                    dk = "k1_venue_book_stale"
                s["fill_dec_key"] = dk
                s["dec_se"] = dr.get("s_e_bp")
                s["dec_res"] = dr.get("nowcast_resid_bp")
                v = dr.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                s["dec_mid"] = 0.5 * (bid + ask) if (bid is not None and ask is not None) else None
            else:
                s["fill_dec_key"] = "unknown"
                s["dec_se"] = None
                s["dec_res"] = None
                s["dec_mid"] = None
            post_r0_shadows.append(s)

    print("=== 1. S_E_BP & |RESID| TIME-WEIGHTED DISTRIBUTIONS (R1..R5) ===")
    def tw_pct(pairs, q):
        sp = sorted(pairs, key=lambda x: x[1])
        tot = sum(w for w, _ in sp)
        acc = 0.0
        for w, v in sp:
            acc += w
            if acc >= q * tot:
                return v
        return sp[-1][1]
    tot_se_w = sum(w for w, _ in se_all)
    print(f"  s_e_bp all (tw={tot_se_w:.0f}s): p10={tw_pct(se_all, 0.1):.3f} p25={tw_pct(se_all, 0.25):.3f} p50={tw_pct(se_all, 0.5):.3f} p75={tw_pct(se_all, 0.75):.3f} p95={tw_pct(se_all, 0.95):.3f}")
    print(f"    share >=0.5 bp: {sum(w for w, v in se_all if v >= 0.5)/tot_se_w*100:.1f}%, >=0.8 bp: {sum(w for w, v in se_all if v >= 0.8)/tot_se_w*100:.1f}%, >=1.0 bp: {sum(w for w, v in se_all if v >= 1.0)/tot_se_w*100:.1f}%")
    tot_r_w = sum(w for w, _ in resid_all)
    print(f"  |resid| all (tw={tot_r_w:.0f}s): p50={tw_pct(resid_all, 0.5):.3f} p90={tw_pct(resid_all, 0.9):.3f} p95={tw_pct(resid_all, 0.95):.3f} p99={tw_pct(resid_all, 0.99):.3f}")
    k3_trip_mags.sort()
    if k3_trip_mags:
        print(f"  k3_nowcast trip peak |e| (n={len(k3_trip_mags)}): min={k3_trip_mags[0]:.2f} p50={k3_trip_mags[len(k3_trip_mags)//2]:.2f} p90={k3_trip_mags[int(0.9*(len(k3_trip_mags)-1))]:.2f} max={k3_trip_mags[-1]:.2f} bp")
        print(f"    trips in [2.0, 2.5): {sum(1 for x in k3_trip_mags if x < 2.5)}/{len(k3_trip_mags)}, [2.5, 3.0): {sum(1 for x in k3_trip_mags if 2.5 <= x < 3.0)}, >=3.0: {sum(1 for x in k3_trip_mags if x >= 3.0)}")

    print("\n=== 2. 'nowcast off near 50c, last 120 s' SLICED BY MONEYNESS & S_E / RESID (size=1.0, R1..R5) ===")
    nc_rows = [s for s in post_r0_shadows if s["size"] == 1.0 and s["fill_dec_key"] == "nowcast off near 50c, last 120 s"]
    for slot_lbl, anch, off in [("touch|k0", "touch", 0), ("touch|k1", "touch", 1), ("reservation|k2", "reservation", 2)]:
        sub = [s for s in nc_rows if s["anchor"] == anch and s["offset"] == off]
        print(f"\n  {slot_lbl} (total {len(sub)}):")
        for lbl, fn in [
            ("in_band [0.20,0.40]", lambda r: r["dec_mid"] is not None and 0.20 <= abs(r["dec_mid"] - 0.5) <= 0.40),
            ("near_50c [0.00,0.20)", lambda r: r["dec_mid"] is not None and abs(r["dec_mid"] - 0.5) < 0.20),
            ("se in [0.5,1.0) & |e|<1", lambda r: r["dec_se"] is not None and 0.5 <= r["dec_se"] < 1.0 and (not r["dec_res"] or abs(r["dec_res"][-1]) < 1.0)),
            ("se >= 1.0 or |e| >= 1.0", lambda r: (r["dec_se"] is not None and r["dec_se"] >= 1.0) or (bool(r["dec_res"]) and abs(r["dec_res"][-1]) >= 1.0)),
        ]:
            g = [s for s in sub if fn(s)]
            if g:
                print(f"    {lbl:28s}: " + summarize(g))

    print("\n=== 3. PER-REGIME SHADOW LADDER (R3 vs R4 vs R5/85164, size=1.0) ===")
    for reg in ("R3_gamma_gtd30", "R4_trend_base3c", "R5_trend_ab_only"):
        print(f"\n  Regime {reg} (ALL ticks):")
        for anch, off in [("touch", 0), ("touch", 1), ("touch", 2), ("fair", 1), ("fair", 2), ("reservation", 1), ("reservation", 2)]:
            sub = [s for s in post_r0_shadows if s["regime"] == reg and s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off]
            if sub:
                print(f"    {anch:11s}|k{off}: " + summarize(sub))
        print(f"  Regime {reg} (WHILE QUOTING ONLY):")
        for anch, off in [("touch", 0), ("touch", 1), ("touch", 2), ("reservation", 1), ("reservation", 2)]:
            sub = [s for s in post_r0_shadows if s["regime"] == reg and s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off and s["fill_dec_key"] == "quoting"]
            if sub:
                print(f"    {anch:11s}|k{off}: " + summarize(sub))

    print("\n=== 4. IN 85164 SPECIFICALLY: 'nowcast off near 50c, last 120 s' BY ANCHOR/OFFSET (size=1.0) ===")
    s_85 = [s for s in post_r0_shadows if s["run"] == "20261208T150030Z-85164" and s["size"] == 1.0 and s["fill_dec_key"] == "nowcast off near 50c, last 120 s"]
    for anch, off in [("touch", 0), ("touch", 1), ("touch", 2), ("fair", 1), ("fair", 2), ("reservation", 1), ("reservation", 2)]:
        sub = [s for s in s_85 if s["anchor"] == anch and s["offset"] == off]
        if sub:
            print(f"  {anch:11s}|k{off}: " + summarize(sub))


if __name__ == "__main__":
    main()
