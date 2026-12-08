"""W2 Audit Part 6: Quote depth behind touch, h/widen decomposition, 81211 venue checks, K3/no-quote/trend slicing."""

from __future__ import annotations

import bisect
import json
import sys
from collections import Counter, defaultdict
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
    return f"{v:+.2f}c (n_w={n_c})" if lo is None else f"{v:+.2f}c [{lo:+.2f}, {hi:+.2f}] (n_w={n_c})"


def summarize(rows: list[dict]) -> str:
    qty = sum(r["qty"] for r in rows)
    parts = [f"fills={len(rows):4d} qty={qty:6.1f}"]
    for h in ("5", "30", "settle"):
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

    ev_by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob("events_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("run"):
                        ev_by_run[r["run"]].append(r)

    fills_by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob("fills_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    r = json.loads(line)
                    if r.get("run") and r.get("kind") == "fill":
                        fills_by_run[r["run"]].append(r)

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

    print("=== 1. FULL HISTOGRAM: QUOTE DISTANCE BEHIND TOUCH & H DISTRIBUTION (R1..R5) ===")
    dist_touch = []
    fill_dist_touch = []
    h_quoting = []
    widen_est = []  # estimate delta * s_e when s_e >= 0.5
    for rid, man in sorted(manifests.items()):
        p = man.get("params", {})
        if classify_regime(p) == "R0_theta0.5":
            continue
        for a in dec_by_run.get(rid, []):
            if a.get("key") != "quoting":
                continue
            if a.get("h") is not None:
                h_quoting.append(a["h"])
            v = a.get("venue") or {}
            bid, ask = v.get("bid"), v.get("ask")
            if bid is None or ask is None:
                continue
            for sd, px, _ in (a.get("own") or []):
                d = round((bid - px) * 100) if sd == "bid" else round((px - ask) * 100)
                dist_touch.append(d)
        for f in fills_by_run.get(rid, []):
            if kpi.is_ghost(f):
                continue
            if f["side"] == "bid" and f.get("bid") is not None:
                fill_dist_touch.append(round((f["bid"] - f["price"]) * 100))
            elif f["side"] == "ask" and f.get("ask") is not None:
                fill_dist_touch.append(round((f["price"] - f["ask"]) * 100))

    c = Counter(dist_touch)
    tot = len(dist_touch)
    print(f"  Resting quote ticks behind touch (n={tot}):")
    for k in sorted(c):
        if -1 <= k <= 10:
            print(f"    {k:+3d} ticks: {c[k]:5d} ({c[k]/tot*100:5.1f}%)")
    print(f"    >10 ticks: {sum(v for k, v in c.items() if k > 10)} ({sum(v for k, v in c.items() if k > 10)/tot*100:5.1f}%)")
    cf = Counter(fill_dist_touch)
    totf = len(fill_dist_touch)
    print(f"  At FILL time, ticks behind touch (n={totf}):")
    for k in sorted(cf):
        if -3 <= k <= 8:
            print(f"    {k:+3d} ticks: {cf[k]:5d} ({cf[k]/totf*100:5.1f}%)")
    h_quoting.sort()
    print(f"  h while quoting (n={len(h_quoting)}): p10={h_quoting[int(0.1*len(h_quoting))]:.3f} p50={h_quoting[len(h_quoting)//2]:.3f} p90={h_quoting[int(0.9*len(h_quoting))]:.3f} p95={h_quoting[int(0.95*len(h_quoting))]:.3f}")

    print("\n=== 2. WHY DID 81211 SPEND 96.7s IN 'venue checks wait'? ===")
    for e in ev_by_run.get("20261208T052827Z-81211", []):
        if e.get("kind") in ("venue_check", "venue_check_summary", "start", "window", "cancel_all"):
            print(f"  t={e['t']:.2f} {e['kind']}: { {k: v for k, v in e.items() if k not in ('t', 'run', 'params')} }")

    print("\n=== 3. K3_NOWCAST & NO_QUOTE & BLOCKED SHADOW COUNTERFACTUALS SLICED (size=1.0, R1..R5) ===")
    post_r0_shadows = []
    for rid, man in sorted(manifests.items()):
        p = man.get("params", {})
        if classify_regime(p) == "R0_theta0.5":
            continue
        drows = sorted(dec_by_run.get(rid, []), key=lambda x: x["t"])
        dts = [x["t"] for x in drows]
        m = shadow_marks[rid]
        for s in shadows_by_run.get(rid, []):
            s["marks"] = m.get(s["sid"], {})
            idx = bisect.bisect_right(dts, s["t"]) - 1
            if idx >= 0 and drows[idx]["slug"] == s["slug"] and (s["t"] - dts[idx]) <= 5.0:
                dr = drows[idx]
                s["fill_dec_key"] = dr.get("key") or "other"
                s["fill_dec_reason"] = str(dr.get("reason") or "")
                v = dr.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                s["dec_mid"] = 0.5 * (bid + ask) if (bid is not None and ask is not None) else None
                post_r0_shadows.append(s)

    print("  -- halt:k3_nowcast by moneyness --")
    for anch, off in [("touch", 0), ("touch", 1), ("reservation", 2)]:
        sub = [s for s in post_r0_shadows if s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off and s["fill_dec_key"] == "halt:k3_nowcast"]
        ib = [s for s in sub if s["dec_mid"] is not None and 0.20 <= abs(s["dec_mid"] - 0.5) <= 0.40]
        n50 = [s for s in sub if s["dec_mid"] is not None and abs(s["dec_mid"] - 0.5) < 0.20]
        print(f"    {anch:11s}|k{off} ALL    : " + summarize(sub))
        if ib:
            print(f"    {anch:11s}|k{off} IN_BAND: " + summarize(ib))
        if n50:
            print(f"    {anch:11s}|k{off} NEAR50 : " + summarize(n50))

    print("\n  -- bid/ask blocked: trend_guard vs risk_limit (touch|k0 & reservation|k2, size=1.0) --")
    for anch, off in [("touch", 0), ("touch", 1), ("reservation", 2)]:
        sub_tr = [
            s for s in post_r0_shadows
            if s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off
            and s["fill_dec_key"] in ("bid blocked", "ask blocked")
            and "trend" in s["fill_dec_reason"]
        ]
        sub_rk = [
            s for s in post_r0_shadows
            if s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off
            and s["fill_dec_key"] in ("bid blocked", "ask blocked")
            and "trend" not in s["fill_dec_reason"]
        ]
        if sub_tr:
            print(f"    {anch:11s}|k{off} trend_guard: " + summarize(sub_tr))
        if sub_rk:
            print(f"    {anch:11s}|k{off} risk_limit : " + summarize(sub_rk))


if __name__ == "__main__":
    main()
