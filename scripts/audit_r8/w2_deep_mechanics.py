"""W2 Audit Part 4: Exact mechanics of no-quote/cooldown/settling, K1, K3/s_e, delta/latency, and live quote depth."""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from strategy.live import kpi  # noqa: E402

LIVE_DIR = ROOT / "data" / "live_us" / "live"


def load_jsonl_by_run(prefix: str) -> dict[str, list[dict]]:
    by_run: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(LIVE_DIR.glob(f"{prefix}_*.jsonl")):
        with p.open(encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                r = json.loads(line)
                if "run" in r:
                    by_run[r["run"]].append(r)
    return by_run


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


def main() -> None:
    manifests = {
        p.stem.removeprefix("manifest_"): json.loads(p.read_text(encoding="utf-8"))
        for p in sorted(LIVE_DIR.glob("manifest_*.json"))
    }
    dec_by_run = load_jsonl_by_run("decisions")
    ev_by_run = load_jsonl_by_run("events")
    fills_by_run = load_jsonl_by_run("fills")

    print("=== 1. EXACT REQUOTE-TO-PLACE GAP & ONE-SIDED + TWO-SIDED COOLDOWN/SETTLING LOSS ===")
    # For every 'canceled' event with why in ('requote', 'refresh good-till'), find the next 'placed'
    # event on the SAME (run, slug? or side) before any blocking reason intervenes.
    # Also analyze 'no quote' ticks in decisions directly: why was own empty while wants non-empty?
    nq_cause_time: Counter = Counter()
    nq_cause_by_run: dict[str, Counter] = defaultdict(Counter)
    side_gap_by_reason: Counter = Counter()
    side_gap_counts: Counter = Counter()
    onesided_quoting_gap_s: Counter = Counter()  # when quoting=True, one side wanted & not blocked, yet missing from own!

    for rid in sorted(manifests):
        p = manifests[rid].get("params", {})
        reg = classify_regime(p)
        if reg == "R0_theta0.5":
            continue
        cooldown_s = float(p.get("min_requote_ms") or 0.0) / 1000.0
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        evs = sorted(ev_by_run.get(rid, []), key=lambda e: e["t"])

        # Track placed/canceled timestamps per side
        last_place_t: dict[str, float] = {}
        last_cancel: dict[str, tuple[float, str]] = {}
        last_recon_t = -1e18
        ei = 0

        # Measure cancel->place gap for requote/refresh cancels when next decision is still wanting that side
        open_gaps: dict[str, tuple[float, str, float]] = {}  # side -> (cancel_t, why, last_place_t)

        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            t = a["t"]
            while ei < len(evs) and evs[ei]["t"] <= t:
                e = evs[ei]
                k = e.get("kind")
                if k == "placed":
                    sd = e.get("side")
                    last_place_t[sd] = e["t"]
                    if sd in open_gaps:
                        ct, cwhy, pt = open_gaps.pop(sd)
                        gap = e["t"] - ct
                        if gap < 10.0:
                            side_gap_by_reason[cwhy] += gap
                            side_gap_counts[cwhy] += 1
                elif k == "canceled":
                    sd = e.get("side")
                    cwhy = str(e.get("why"))
                    last_cancel[sd] = (e["t"], cwhy)
                    if cwhy in ("requote", "refresh good-till"):
                        open_gaps[sd] = (e["t"], cwhy, last_place_t.get(sd, -1e18))
                elif k == "reconcile":
                    last_recon_t = e["t"]
                ei += 1

            key = a.get("key")
            wants = a.get("wants") or []
            own = a.get("own") or []
            own_sides = {o[0] for o in own}
            want_sides = {w[0] for w in wants}

            # Clear open_gaps if the side is no longer wanted (e.g. entered band exit / halt)
            for sd in list(open_gaps):
                if sd not in want_sides and key != "no quote":
                    open_gaps.pop(sd, None)

            if key == "no quote":
                # Why are all wanted sides missing from own?
                if not wants:
                    nq_cause_time["empty_wants"] += dt
                    nq_cause_by_run[rid]["empty_wants"] += dt
                else:
                    # Check each wanted side: is it in cooldown since last_place_t, or settling after cancel?
                    reasons_side = []
                    for sd in want_sides:
                        lp = last_place_t.get(sd)
                        lc = last_cancel.get(sd)
                        in_cd = (lp is not None and (t - lp) < cooldown_s)
                        recent_c = (lc is not None and (t - lc[0]) < 3.0)
                        if in_cd:
                            cwhy = lc[1] if lc else "unknown"
                            reasons_side.append(f"cooldown({cwhy})")
                        elif recent_c:
                            reasons_side.append(f"settling({lc[1]})")
                        else:
                            reasons_side.append("other")
                    lbl = "+".join(sorted(set(reasons_side)))
                    nq_cause_time[lbl] += dt
                    nq_cause_by_run[rid][lbl] += dt
            elif key == "quoting":
                # Check if a wanted side is missing from own!
                missing = want_sides - own_sides
                for sd in missing:
                    lp = last_place_t.get(sd)
                    lc = last_cancel.get(sd)
                    if lp is not None and (t - lp) < cooldown_s:
                        onesided_quoting_gap_s[f"1side_cooldown({lc[1] if lc else '?'})"] += dt
                    elif lc is not None and (t - lc[0]) < 3.0:
                        onesided_quoting_gap_s[f"1side_settling({lc[1]})"] += dt
                    else:
                        onesided_quoting_gap_s["1side_other"] += dt

    print("  'no quote' breakdown (R1..R5, total = %.1f s):" % sum(nq_cause_time.values()))
    for k, v in nq_cause_time.most_common():
        print(f"    {k:55s}: {v:6.1f} s")
    print("  In 85164 specifically:", dict(nq_cause_by_run.get("20261208T150030Z-85164", {})))
    print("  In 81211 specifically:", dict(nq_cause_by_run.get("20261208T052827Z-81211", {})))
    print("  In 77893 specifically:", dict(nq_cause_by_run.get("20261208T045750Z-77893", {})))

    print("\n  One-sided missing while key=='quoting' (R1..R5):")
    for k, v in onesided_quoting_gap_s.most_common():
        print(f"    {k:55s}: {v:6.1f} s")

    print("\n  Total side-gap seconds (cancel->next place when no blocker intervened, R1..R5):")
    for k, v in side_gap_by_reason.most_common():
        n = side_gap_counts[k]
        print(f"    {k:30s}: {v:6.1f} s across {n} cancels (mean {v/n:.3f} s)")

    print("\n=== 2. K1_FEED TRIPS & RESET WAIT BY BOOK STATE (R1..R5) ===")
    k1_book_state: Counter = Counter()
    k1_trip_events = 0
    for rid in sorted(manifests):
        if classify_regime(manifests[rid].get("params", {})) == "R0_theta0.5":
            continue
        evs = ev_by_run.get(rid, [])
        k1_trips = [e for e in evs if e.get("kind") == "kill_switch" and e.get("name") == "k1_feed" and e.get("state") == "tripped"]
        k1_trip_events += len(k1_trips)
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            k = a.get("key") or ""
            if k.startswith("feed healthy") or k.startswith("venue book") or k == "no venue book" or "stale" in k:
                v = a.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                if bid is None or ask is None:
                    bs = "one_sided_or_empty"
                else:
                    m = abs(0.5 * (bid + ask) - 0.5)
                    bs = "in_band" if 0.20 <= m <= 0.40 else ("near_50c" if m < 0.20 else "deep_tail")
                kind = "feed_healthy_wait" if k.startswith("feed healthy") else "raw_stale"
                k1_book_state[(kind, bs)] += dt
    print(f"  Total k1_feed trip events (R1..R5): {k1_trip_events}")
    for (kind, bs), v in k1_book_state.most_common():
        print(f"    {kind:20s} | {bs:20s}: {v:6.1f} s")

    print("\n=== 3. K3_NOWCAST TRIPS, S_E_BP, AND DELTA/LATENCY RULE (R1..R5) ===")
    k3_trip_reasons: list[tuple[str, str]] = []
    dl_stats = {"n_ticks": 0, "dt_s": 0.0, "nowcast_ok_true_s": 0.0, "nowcast_ok_false_s": 0.0, "h_vals": [], "sig_vals": []}
    for rid in sorted(manifests):
        p = manifests[rid].get("params", {})
        if classify_regime(p) == "R0_theta0.5":
            continue
        evs = ev_by_run.get(rid, [])
        for e in evs:
            if e.get("kind") == "kill_switch" and e.get("name") == "k3_nowcast" and e.get("state") == "tripped":
                k3_trip_reasons.append((rid, str(e.get("reason"))))
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            if a.get("key") == "delta/latency rule":
                dl_stats["n_ticks"] += 1
                dl_stats["dt_s"] += dt
                se = a.get("s_e_bp")
                if se is not None and se < p.get("s_e_max_bp", 0.5):
                    dl_stats["nowcast_ok_true_s"] += dt
                else:
                    dl_stats["nowcast_ok_false_s"] += dt
                if a.get("h") is not None:
                    dl_stats["h_vals"].append(a["h"])
                if a.get("sigma_bp") is not None:
                    dl_stats["sig_vals"].append(a["sigma_bp"])
    print(f"  k3_nowcast trips (R1..R5): {len(k3_trip_reasons)}")
    for rid, r in k3_trip_reasons[:15]:
        print(f"    {rid}: {r}")
    if dl_stats["h_vals"]:
        hv = sorted(dl_stats["h_vals"])
        sv = sorted(dl_stats["sig_vals"])
        print(f"  delta/latency rule: {dl_stats['dt_s']:.1f} s ({dl_stats['n_ticks']} dec rows), se<0.5={dl_stats['nowcast_ok_true_s']:.1f}s, se>=0.5={dl_stats['nowcast_ok_false_s']:.1f}s")
        print(f"    h p50={hv[len(hv)//2]:.4f} p95={hv[int(0.95*(len(hv)-1))]:.4f} | sigma_bp p50={sv[len(sv)//2]:.2f} max={sv[-1]:.2f}")

    print("\n=== 4. LIVE QUOTE PLACEMENT DEPTH BEHIND TOUCH & FAIR (R1..R5) ===")
    # Compare placed quote price vs venue touch & mid/p_fair at placement and at fill time
    dist_touch_ticks = []
    dist_mid_ticks = []
    fill_dist_touch = []
    fill_h_vals = []
    for rid in sorted(manifests):
        if classify_regime(manifests[rid].get("params", {})) == "R0_theta0.5":
            continue
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        for a in drows:
            if a.get("key") != "quoting":
                continue
            v = a.get("venue") or {}
            bid, ask = v.get("bid"), v.get("ask")
            if bid is None or ask is None:
                continue
            mid = 0.5 * (bid + ask)
            for sd, px, _ in (a.get("own") or []):
                if sd == "bid":
                    dist_touch_ticks.append(round((bid - px) * 100))
                    dist_mid_ticks.append(round((mid - px) * 100, 1))
                else:
                    dist_touch_ticks.append(round((px - ask) * 100))
                    dist_mid_ticks.append(round((px - mid) * 100, 1))
        for f in fills_by_run.get(rid, []):
            if f.get("kind") != "fill" or kpi.is_ghost(f):
                continue
            if f["side"] == "bid" and f.get("bid") is not None:
                fill_dist_touch.append(round((f["bid"] - f["price"]) * 100))
            elif f["side"] == "ask" and f.get("ask") is not None:
                fill_dist_touch.append(round((f["price"] - f["ask"]) * 100))

    if dist_touch_ticks:
        c = Counter(dist_touch_ticks)
        tot = len(dist_touch_ticks)
        print(f"  Resting quote distance behind touch (ticks, n={tot} quote-rows): " +
              ", ".join(f"{k}t:{v/tot*100:.1f}%" for k, v in sorted(c.items())[:8]))
        s_mid = sorted(dist_mid_ticks)
        print(f"  Resting quote distance from mid (cents): p10={s_mid[int(0.1*tot)]:.1f} p50={s_mid[tot//2]:.1f} p90={s_mid[int(0.9*tot)]:.1f}")
    if fill_dist_touch:
        cf = Counter(fill_dist_touch)
        totf = len(fill_dist_touch)
        print(f"  At FILL time, distance from touch (ticks, n={totf} fills): " +
              ", ".join(f"{k}t:{v/totf*100:.1f}%" for k, v in sorted(cf.items())[:8]))


if __name__ == "__main__":
    main()
