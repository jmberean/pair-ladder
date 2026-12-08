"""W2 Audit Part 8: Clean regime summary (coalesced K1), in-band uptime budget, and widen=delta*s_e impact."""

from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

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


def coalesce_key(k: str) -> str:
    if k.startswith("feed healthy"):
        return "k1_feed_healthy_reset"
    if k.startswith("venue book") or k == "no venue book" or "stale" in k:
        return "k1_raw_stale"
    return k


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

    reg_counts: dict[str, Counter] = defaultdict(Counter)
    reg_inband: dict[str, Counter] = defaultdict(Counter)
    reg_wins: dict[str, set[str]] = defaultdict(set)
    # Also compute h decomposition on quoting ticks in R1..R5
    h_vals = []
    widen_vals = []
    base_h_vals = []

    for rid, man in sorted(manifests.items()):
        p = man.get("params", {})
        reg = classify_regime(p)
        drows = sorted(dec_by_run.get(rid, []), key=lambda x: x["t"])
        for a, b in zip(drows, drows[1:], strict=False):
            dt = min(b["t"] - a["t"], 5.0)
            k = coalesce_key(a.get("key") or "other")
            reg_counts[reg][k] += dt
            if a.get("slug"):
                reg_wins[reg].add(a["slug"])
            v = a.get("venue") or {}
            bid, ask = v.get("bid"), v.get("ask")
            mid = 0.5 * (bid + ask) if (bid is not None and ask is not None) else None
            in_band = mid is not None and (0.18 <= abs(mid - 0.5) <= 0.42)
            if k == "quoting" or in_band:
                reg_inband[reg][k] += dt

            if reg != "R0_theta0.5" and k == "quoting" and a.get("h") is not None:
                h = a["h"]
                se = a.get("s_e_bp")
                sig = a.get("sigma_bp")
                c0 = p.get("c0", 0.005)
                c1 = p.get("c1", 1.5)
                tau_gap = max(0.0, p.get("our_reaction_p95_s", 0.15) - p.get("competitor_reaction_s", 0.01) - p.get("venue_taker_delay_s", 0.0)) + p.get("tau_floor_s", 0.05)
                lat_coeff = c1 / 100.0 * (sig or 1.0) * math.sqrt(tau_gap)
                # Note: h = max(h_min, c0 + delta/100 * (c1*sigma*sqrt(tau) + widen_se))
                res = a.get("nowcast_resid_bp")
                nc_ok = se is not None and se < p.get("s_e_max_bp", 0.5) and (not res or all(abs(x) < p.get("nowcast_resid_bp", 1.0) for x in res))
                if not nc_ok and se is not None and h > c0 + 1e-6:
                    # Estimate delta_c_per_bp from h = c0 + |delta|/100 * (c1*sig*sqrt(tau) + se)
                    denom = lat_coeff + se / 100.0
                    if denom > 0:
                        est_delta_100 = (h - c0) / denom
                        widen_est = est_delta_100 * (se / 100.0)
                        h_vals.append((dt, h))
                        widen_vals.append((dt, widen_est))
                        base_h_vals.append((dt, c0 + est_delta_100 * lat_coeff))
                else:
                    h_vals.append((dt, h))
                    widen_vals.append((dt, 0.0))
                    base_h_vals.append((dt, h))

    print("=== 1. COALESCED REGIME TIME BUDGET (TOTAL LIVE vs IN-BAND QUOTABLE) ===")
    for reg in sorted(reg_counts):
        c = reg_counts[reg]
        tot = sum(c.values())
        ex_op = tot - c.get("paused by operator", 0.0)
        q = c.get("quoting", 0.0)
        ib = reg_inband[reg]
        ib_ex_op = sum(v for k, v in ib.items() if k != "paused by operator")
        print(f"\n{reg} (windows={len(reg_wins[reg])}, live={tot:.1f}s, ex-op={ex_op:.1f}s, in-band-ex-op={ib_ex_op:.1f}s):")
        print(f"  Quoting uptime: {q:.1f}s ({q/tot*100:.1f}% of live, {q/ex_op*100 if ex_op else 0:.1f}% ex-op, {q/ib_ex_op*100 if ib_ex_op else 0:.1f}% of in-band ex-op)")
        for k, v in c.most_common():
            ibv = ib.get(k, 0.0)
            print(f"    {k:36s}: {v:7.1f} s ({v/tot*100:5.1f}% live) | in-band: {ibv:6.1f} s ({ibv/ib_ex_op*100 if ib_ex_op else 0:5.1f}% ib)")

    if h_vals:
        tw = sum(w for w, _ in h_vals)
        mean_h = sum(w * x for w, x in h_vals) / tw * 100
        mean_widen = sum(w * x for w, x in widen_vals) / tw * 100
        mean_base = sum(w * x for w, x in base_h_vals) / tw * 100
        frac_widened = sum(w for w, x in widen_vals if x > 0) / tw * 100
        print(f"\n=== 2. WIDEN = DELTA * S_E IMPACT ON H WHILE QUOTING (R1..R5, tw={tw:.1f}s) ===")
        print(f"  Time-weighted mean h: {mean_h:.2f}c | base h (without widen): {mean_base:.2f}c | widen contribution: {mean_widen:.2f}c (active {frac_widened:.1f}% of quoting time)")


if __name__ == "__main__":
    main()
