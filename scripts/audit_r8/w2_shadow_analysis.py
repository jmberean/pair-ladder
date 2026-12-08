"""W2 Audit Part 3: Window-clustered shadow ladder, blocker counterfactuals, and moneyness analysis."""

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


def load_all() -> tuple[dict, dict, dict, dict]:
    manifests = {
        p.stem.removeprefix("manifest_"): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(LIVE_DIR.glob("manifest_*.json"))
    }
    shadows_by_run: dict[str, list[dict]] = defaultdict(list)
    shadow_marks_by_run: dict[str, dict[str, dict[str, float]]] = defaultdict(lambda: defaultdict(dict))
    for p in sorted(LIVE_DIR.glob("shadow_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                rid = r.get("run")
                if not rid:
                    continue
                if r.get("kind") == "shadow_fill":
                    shadows_by_run[rid].append(r)
                elif r.get("kind") == "mark":
                    shadow_marks_by_run[rid][r["id"]][r["h"]] = r["cents"]

    dec_by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob("decisions_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if r.get("run"):
                    dec_by_run[r["run"]].append(r)

    fills_by_run: dict[str, list[dict]] = defaultdict(list)
    fill_marks_by_run: dict[str, dict[str, dict[str, dict]]] = defaultdict(lambda: defaultdict(dict))
    for p in sorted(LIVE_DIR.glob("fills_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                rid = r.get("run")
                if not rid:
                    continue
                if r.get("kind") == "fill":
                    fills_by_run[rid].append(r)
                elif r.get("kind") == "mark":
                    fill_marks_by_run[rid][r["id"]][r["h"]] = r

    # Attach marks
    for rid, rows in shadows_by_run.items():
        m = shadow_marks_by_run[rid]
        for r in rows:
            r["marks"] = m.get(r["sid"], {})
    for rid, rows in fills_by_run.items():
        m = fill_marks_by_run[rid]
        for r in rows:
            kept = {}
            for h, mr in m.get(r["fid"], {}).items():
                if kpi.is_ghost(r) or kpi.mark_timely(
                    h, mr.get("lag_s"), at_h=mr.get("at_h"), mid_age_s=mr.get("mid_age_s")
                ):
                    kept[h] = mr["cents"]
            r["marks"] = kept

    # Join decision key at fill time to each shadow fill
    for rid, rows in shadows_by_run.items():
        drows = sorted(dec_by_run.get(rid, []), key=lambda x: x["t"])
        dts = [x["t"] for x in drows]
        for r in rows:
            idx = bisect.bisect_right(dts, r["t"]) - 1
            if idx >= 0 and drows[idx]["slug"] == r["slug"] and (r["t"] - dts[idx]) <= 5.0:
                dk = drows[idx].get("key") or "other"
                if dk.startswith("feed healthy"):
                    dk = "k1_feed_healthy_wait"
                elif dk.startswith("venue book") or dk == "no venue book":
                    dk = "k1_venue_book_stale"
                r["fill_dec_key"] = dk
                v = drows[idx].get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                r["dec_mid"] = 0.5 * (bid + ask) if (bid is not None and ask is not None) else None
                r["dec_p_fair"] = drows[idx].get("p_fair")
                r["dec_h"] = drows[idx].get("h")
            else:
                r["fill_dec_key"] = "unknown"
                r["dec_mid"] = None
                r["dec_p_fair"] = None
                r["dec_h"] = None

    return manifests, shadows_by_run, dec_by_run, fills_by_run


def fmt_ci(d: dict) -> str:
    v = d.get("value")
    if v is None:
        return "-"
    lo, hi = d.get("lo"), d.get("hi")
    n_c = d.get("n_clusters")
    if lo is None:
        return f"{v:+.2f}c (n_w={n_c})"
    return f"{v:+.2f}c [{lo:+.2f}, {hi:+.2f}] (n_w={n_c})"


def summarize_rows(rows: list[dict], horizons: tuple[str, ...] = ("5", "30", "settle")) -> str:
    n_f = len(rows)
    qty = sum(r["qty"] for r in rows)
    parts = [f"fills={n_f:4d} qty={qty:7.1f}"]
    for h in horizons:
        sub = [(r["slug"], r["qty"] * r["marks"][h], r["qty"]) for r in rows if r["marks"].get(h) is not None]
        if not sub:
            parts.append(f"{h}:-")
        else:
            ci = kpi.ratio_ci(sub)
            parts.append(f"{h}:{fmt_ci(ci)}")
    return " | ".join(parts)


def main() -> None:
    manifests, shadows_by_run, dec_by_run, fills_by_run = load_all()

    # Map runs to regimes (excluding R0_theta0.5 for main strategy tables, but show R0 separately)
    runs_by_reg: dict[str, list[str]] = defaultdict(list)
    for rid, man in sorted(manifests.items()):
        reg = classify_regime(man.get("params", {}))
        runs_by_reg[reg].append(rid)

    all_shadows = []
    post_r0_shadows = []
    post_r0_fills = []
    for reg, rids in sorted(runs_by_reg.items()):
        for rid in rids:
            for s in shadows_by_run.get(rid, []):
                s["regime"] = reg
                all_shadows.append(s)
                if reg != "R0_theta0.5":
                    post_r0_shadows.append(s)
            if reg != "R0_theta0.5":
                for f in fills_by_run.get(rid, []):
                    if not kpi.is_ghost(f):
                        f["regime"] = reg
                        post_r0_fills.append(f)

    # Note: a window slug can span two consecutive runs, so cluster key = slug (window is the unit).
    print("=== 1. REAL FILLS vs SHADOW LADDER (size=1.0, post-R0 regimes R1..R5) ===")
    print("REAL FILLS (non-ghost, R1..R5):")
    print("  " + summarize_rows(post_r0_fills, ("1", "5", "30", "settle")))
    for reg in ("R1_theta1.5_no_hyst", "R2_hyst_no_gamma", "R3_gamma_gtd30", "R4_trend_base3c", "R5_trend_ab_only"):
        rf = [f for f in post_r0_fills if f["regime"] == reg]
        if rf:
            print(f"  {reg:20s}: " + summarize_rows(rf, ("5", "30", "settle")))

    print("\nSHADOW LADDER (size=1.0, R1..R5, ALL ticks):")
    for anchor in ("touch", "fair", "reservation"):
        offs = (0, 1, 2, 3) if anchor == "touch" else (1, 2, 3)
        for k in offs:
            sub = [s for s in post_r0_shadows if s["size"] == 1.0 and s["anchor"] == anchor and s["offset"] == k]
            print(f"  {anchor:11s}|k{k}: " + summarize_rows(sub))

    print("\nSHADOW LADDER WHILE LIVE WAS QUOTING ONLY (fill_dec_key == 'quoting', size=1.0, R1..R5):")
    for anchor in ("touch", "fair", "reservation"):
        offs = (0, 1, 2, 3) if anchor == "touch" else (1, 2, 3)
        for k in offs:
            sub = [
                s for s in post_r0_shadows
                if s["size"] == 1.0 and s["anchor"] == anchor and s["offset"] == k
                and s["fill_dec_key"] == "quoting"
            ]
            print(f"  {anchor:11s}|k{k}: " + summarize_rows(sub))

    print("\n=== 2. COUNTERFACTUAL MARKOUTS BY BLOCKING REASON (touch|k0 vs touch|k1 vs reservation|k2, size=1.0, R1..R5) ===")
    print("--- 2a. Grouped by FILL-TIME decision key (touch|k0, size=1.0) ---")
    by_dk: dict[str, list[dict]] = defaultdict(list)
    for s in post_r0_shadows:
        if s["size"] == 1.0 and s["anchor"] == "touch" and s["offset"] == 0:
            by_dk[s["fill_dec_key"]].append(s)
    for dk, rows in sorted(by_dk.items(), key=lambda x: -len(x[1])):
        print(f"  {dk:34s}: " + summarize_rows(rows))

    print("\n--- 2b. Grouped by FILL-TIME decision key (touch|k1, size=1.0) ---")
    by_dk1: dict[str, list[dict]] = defaultdict(list)
    for s in post_r0_shadows:
        if s["size"] == 1.0 and s["anchor"] == "touch" and s["offset"] == 1:
            by_dk1[s["fill_dec_key"]].append(s)
    for dk, rows in sorted(by_dk1.items(), key=lambda x: -len(x[1])):
        print(f"  {dk:34s}: " + summarize_rows(rows))

    print("\n--- 2c. Grouped by FILL-TIME decision key (reservation|k2, size=1.0) ---")
    by_dkr2: dict[str, list[dict]] = defaultdict(list)
    for s in post_r0_shadows:
        if s["size"] == 1.0 and s["anchor"] == "reservation" and s["offset"] == 2:
            by_dkr2[s["fill_dec_key"]].append(s)
    for dk, rows in sorted(by_dkr2.items(), key=lambda x: -len(x[1])):
        print(f"  {dk:34s}: " + summarize_rows(rows))

    print("\n--- 2d. Grouped by PLACEMENT-TIME 'blocked' field (touch|k0, size=1.0, for comparison with report.txt) ---")
    by_blk: dict[str, list[dict]] = defaultdict(list)
    for s in post_r0_shadows:
        if s["size"] == 1.0 and s["anchor"] == "touch" and s["offset"] == 0:
            by_blk[s["blocked"]].append(s)
    for blk, rows in sorted(by_blk.items(), key=lambda x: -len(x[1])):
        print(f"  {blk:34s}: " + summarize_rows(rows))

    print("\n=== 3. MONEYNESS BAND COMPARISON (|mid - 0.5| at decision, else |price - 0.5|, size=1.0, R1..R5) ===")
    for slot_name, anch, off in [("touch|k0", "touch", 0), ("touch|k1", "touch", 1), ("touch|k2", "touch", 2), ("reservation|k2", "reservation", 2)]:
        print(f"\n  Slot {slot_name}:")
        buckets: dict[str, list[dict]] = defaultdict(list)
        for s in post_r0_shadows:
            if s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off:
                ref = s["dec_mid"] if s["dec_mid"] is not None else s["price"]
                m = abs(ref - 0.5)
                if m < 0.20:
                    b = "[0.00, 0.20) near 50c"
                elif m <= 0.40:
                    b = "[0.20, 0.40] band"
                else:
                    b = "(0.40, 0.50] deep tail"
                buckets[b].append(s)
        for b in ("[0.00, 0.20) near 50c", "[0.20, 0.40] band", "(0.40, 0.50] deep tail"):
            if buckets[b]:
                print(f"    {b:24s}: " + summarize_rows(buckets[b]))

    print("\n=== 4. IN-BAND (|mid - 0.5| in [0.20, 0.40]) BY BLOCKING REASON (touch|k0 & touch|k1, size=1.0, R1..R5) ===")
    for slot_name, anch, off in [("touch|k0", "touch", 0), ("touch|k1", "touch", 1)]:
        print(f"\n  Slot {slot_name} IN-BAND only:")
        ib_by_dk: dict[str, list[dict]] = defaultdict(list)
        for s in post_r0_shadows:
            if s["size"] == 1.0 and s["anchor"] == anch and s["offset"] == off:
                ref = s["dec_mid"] if s["dec_mid"] is not None else s["price"]
                m = abs(ref - 0.5)
                if 0.20 <= m <= 0.40:
                    ib_by_dk[s["fill_dec_key"]].append(s)
        for dk, rows in sorted(ib_by_dk.items(), key=lambda x: -len(x[1])):
            print(f"    {dk:34s}: " + summarize_rows(rows))


if __name__ == "__main__":
    main()
