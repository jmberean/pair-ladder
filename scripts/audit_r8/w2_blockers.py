"""W2 Audit Part 1: Exact time-by-reason breakdown, regime grouping, and blocker mechanics."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"
RUNS_DIR = ROOT / "data" / "live_us" / "runs" / "live"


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


def classify_regime(rid: str, p: dict) -> str:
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
    manifests = {}
    for p in sorted(LIVE_DIR.glob("manifest_*.json")):
        rid = p.stem.removeprefix("manifest_")
        manifests[rid] = json.loads(p.read_text(encoding="utf-8"))

    dec_by_run = load_jsonl_by_run("decisions")
    ev_by_run = load_jsonl_by_run("events")
    kpi_by_run = load_jsonl_by_run("kpi")

    regime_time: dict[str, Counter] = defaultdict(Counter)
    regime_runs: dict[str, list[str]] = defaultdict(list)
    regime_windows: dict[str, set[str]] = defaultdict(set)
    overall_time: Counter = Counter()

    print("=== PER-RUN UPTIME & BLOCKERS ===")
    for rid in sorted(manifests):
        p = manifests[rid].get("params", {})
        reg = classify_regime(rid, p)
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        if len(drows) < 2:
            print(f"{rid} [{reg}]: <2 decision rows ({len(drows)})")
            continue
        by_key: Counter = Counter()
        by_reason_detail: Counter = Counter()
        win_set = set()
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            k = a.get("key") or "other"
            by_key[k] += dt
            by_reason_detail[(k, a.get("reason"))] += dt
            if a.get("slug"):
                win_set.add(a["slug"])
        live_s = sum(by_key.values())
        q_s = by_key.get("quoting", 0.0)
        paused_op = by_key.get("paused by operator", 0.0)
        active_s = live_s - paused_op
        regime_time[reg].update(by_key)
        regime_runs[reg].append(rid)
        regime_windows[reg].update(win_set)
        overall_time.update(by_key)

        top = ", ".join(f"{k}:{v:.1f}s({v/live_s*100:.1f}%)" for k, v in by_key.most_common(6))
        print(
            f"{rid} [{reg}] wins={len(win_set)} live={live_s:.1f}s "
            f"quote={q_s:.1f}s ({q_s/live_s*100:.1f}%, ex-op={q_s/active_s*100 if active_s else 0:.1f}%) | {top}"
        )

        # Inspect s_e_bp distribution in this run
        se_vals = [r["s_e_bp"] for r in drows if r.get("s_e_bp") is not None]
        if se_vals:
            se_vals.sort()
            p50 = se_vals[len(se_vals) // 2]
            p95 = se_vals[int(0.95 * (len(se_vals) - 1))]
            frac_gt_05 = sum(1 for x in se_vals if x >= 0.5) / len(se_vals)
            print(f"    s_e_bp (n={len(se_vals)}): p50={p50:.3f} p95={p95:.3f} max={se_vals[-1]:.3f} frac>=0.5={frac_gt_05:.3f}")

    print("\n=== REGIME TOTALS ===")
    for reg in sorted(regime_time):
        c = regime_time[reg]
        tot = sum(c.values())
        ex_op = tot - c.get("paused by operator", 0.0)
        print(f"\nRegime {reg}: runs={len(regime_runs[reg])} windows={len(regime_windows[reg])} live={tot:.1f}s (ex-op={ex_op:.1f}s)")
        for k, v in c.most_common():
            print(f"  {k:36s}: {v:8.1f} s  ({v/tot*100:5.1f}% of live, {v/ex_op*100 if ex_op else 0:5.1f}% ex-op)")

    tot_all = sum(overall_time.values())
    ex_op_all = tot_all - overall_time.get("paused by operator", 0.0)
    print(f"\n=== ALL RUNS COMBINED (descriptive only, heterogeneous regimes) live={tot_all:.1f}s ex-op={ex_op_all:.1f}s ===")
    for k, v in overall_time.most_common():
        print(f"  {k:36s}: {v:8.1f} s  ({v/tot_all*100:5.1f}% of live, {v/ex_op_all*100 if ex_op_all else 0:5.1f}% ex-op)")

    # Detailed decomposition of 'no quote', 'warming up', 'one-sided book', 'outside moneyness band', 'nowcast off', 'k3_nowcast', 'k1_feed'
    print("\n=== DETAILED SUB-REASONS (ALL RUNS) ===")
    sub_reasons: dict[str, Counter] = defaultdict(Counter)
    m_band_split: Counter = Counter()  # <0.20 vs >0.40 vs edge
    no_quote_causes: Counter = Counter()
    nowcast_off_causes: Counter = Counter()
    one_sided_causes: Counter = Counter()

    for rid in sorted(manifests):
        drows = sorted(dec_by_run.get(rid, []), key=lambda r: r["t"])
        evs = ev_by_run.get(rid, [])
        cancels = sorted([e for e in evs if e.get("kind") == "canceled"], key=lambda e: e["t"])
        places = sorted([e for e in evs if e.get("kind") == "placed"], key=lambda e: e["t"])
        # For each decision row, track last cancel/place times
        ci = 0
        pi = 0
        last_place_by_side = {}
        last_cancel_by_side = {}
        p = manifests[rid].get("params", {})
        cooldown_s = float(p.get("min_requote_ms") or 0.0) / 1000.0
        q_max = float(p.get("q_max") or 10.0)

        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            t = a["t"]
            while ci < len(cancels) and cancels[ci]["t"] <= t:
                last_cancel_by_side[cancels[ci]["side"]] = (cancels[ci]["t"], cancels[ci].get("why"))
                ci += 1
            while pi < len(places) and places[pi]["t"] <= t:
                last_place_by_side[places[pi]["side"]] = places[pi]["t"]
                pi += 1

            k = a.get("key") or "other"
            r = a.get("reason")
            sub_reasons[k][str(r)] += dt

            if k == "outside moneyness band":
                v = a.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                mid = None if (bid is None or ask is None) else 0.5 * (bid + ask)
                if mid is not None:
                    m = abs(mid - 0.5)
                    if m < p.get("min_abs_moneyness", 0.2):
                        m_band_split["near_50c (<0.20)"] += dt
                    elif m > p.get("max_abs_moneyness", 0.4):
                        m_band_split["deep_tail (>0.40)"] += dt
                    else:
                        m_band_split["inside_band_mystery"] += dt
                else:
                    m_band_split["no_mid"] += dt

            if k == "one-sided book":
                v = a.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                if bid is None and ask is None:
                    one_sided_causes["both_empty"] += dt
                elif bid is None:
                    one_sided_causes[f"no_bid (ask={ask})"] += dt
                elif ask is None:
                    one_sided_causes[f"no_ask (bid={bid})"] += dt
                else:
                    one_sided_causes["both_present_mystery"] += dt

            if k == "nowcast off near 50c, last 120 s":
                se = a.get("s_e_bp")
                res = a.get("nowcast_resid_bp")
                s_e_max = p.get("s_e_max_bp", 0.5)
                res_max = p.get("nowcast_resid_bp", 1.0)
                se_bad = se is not None and se >= s_e_max
                res_bad = bool(res) and any(abs(x) >= res_max for x in res)
                nowcast_off_causes[f"se_bad={se_bad},last_res_bad={res_bad}"] += dt

            if k == "no quote":
                wants = a.get("wants") or []
                q = a.get("q") or 0.0
                v = a.get("venue") or {}
                bid, ask = v.get("bid"), v.get("ask")
                # Check if wants non-empty and within cooldown
                in_cd = []
                for w_item in wants:
                    sd = w_item[0]
                    lt = last_place_by_side.get(sd)
                    if lt is not None and (t - lt) < cooldown_s:
                        in_cd.append((sd, round(t - lt, 2), last_cancel_by_side.get(sd, (None, None))[1]))
                if wants and in_cd and len(in_cd) == len(wants):
                    why_c = "+".join(sorted({str(x[2]) for x in in_cd}))
                    no_quote_causes[f"min_requote_ms_cooldown ({why_c})"] += dt
                elif not wants:
                    if abs(q) >= q_max - 1e-9:
                        no_quote_causes["empty_wants:q_max"] += dt
                    elif bid is not None and ask is not None and (bid <= 0.02 or ask >= 0.98):
                        no_quote_causes["empty_wants:near_0_or_1_bound"] += dt
                    else:
                        no_quote_causes[f"empty_wants:other(bid={bid},ask={ask},q={q})"] += dt
                else:
                    # wants non-empty, not all in cooldown -> settling / guard / in-flight / postonly
                    no_quote_causes[f"wants_nonempty_not_cooldown(n={len(wants)})"] += dt

    print("\n--- outside moneyness band split ---")
    for k, v in m_band_split.most_common():
        print(f"  {k:30s}: {v:.1f} s")

    print("\n--- one-sided book causes (top 10) ---")
    for k, v in one_sided_causes.most_common(10):
        print(f"  {k:35s}: {v:.1f} s")

    print("\n--- nowcast off near 50c causes ---")
    for k, v in nowcast_off_causes.most_common():
        print(f"  {k:40s}: {v:.1f} s")

    print("\n--- no quote causes ---")
    for k, v in no_quote_causes.most_common():
        print(f"  {k:55s}: {v:.1f} s")

    print("\n--- warming up sub-reasons ---")
    for k, v in sub_reasons["warming up"].most_common(15):
        print(f"  {k:60s}: {v:.1f} s")

    print("\n--- halt:k1_feed / k1 sub-reasons ---")
    for k_name in sorted(sub_reasons):
        if "k1" in k_name or "feed" in k_name or "stale" in k_name or "halt" in k_name:
            for r, v in sub_reasons[k_name].most_common(10):
                print(f"  [{k_name}] {r[:60]:60s}: {v:.1f} s")

    print("\n--- bid/ask blocked sub-reasons ---")
    for k_name in ("ask blocked", "bid blocked", "bid blocked; ask blocked"):
        if k_name in sub_reasons:
            for r, v in sub_reasons[k_name].most_common(10):
                print(f"  [{k_name}] {r[:70]:70s}: {v:.1f} s")


if __name__ == "__main__":
    main()
