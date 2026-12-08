"""W1 Part 5: Candidate change verification (q0, first-60s, idx_k_z+trend60, <60s) & A/B power.

Read-only on data/. Uses analytics/power.py and strategy/live/kpi.py.
"""

from __future__ import annotations

import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from analytics.power import windows_needed  # noqa: E402
from scripts import fill_outcome_model as fom  # noqa: E402
from scripts.audit_r8 import w1_filters_and_shadow as w1f  # noqa: E402
from scripts.audit_r8 import w1_live_fills as lf  # noqa: E402
from strategy.live import kpi  # noqa: E402


def check_live_levers():
    fills_raw = lf.read_jsonl("fills_*.jsonl")
    events = lf.read_jsonl("events_*.jsonl")
    decisions = lf.read_jsonl("decisions_*.jsonl")
    books, _ = lf.load_books_merged(decisions)
    mkt_outcomes = lf.load_market_outcomes()

    marks_by_fid: dict[str, dict[str, float]] = defaultdict(dict)
    for r in fills_raw:
        if r.get("kind") == "mark" and kpi.mark_timely(
            r["h"], r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")
        ):
            marks_by_fid[r["id"]][r["h"]] = float(r["cents"])

    win_up = dict(mkt_outcomes)
    win_res = set()
    flat_rs = set()
    for e in events:
        k, run, slug = e.get("kind"), e.get("run"), e.get("slug")
        if k in ("window_result", "settled_carryover") and slug and e.get("up_won") is not None:
            win_up[slug] = bool(e["up_won"])
            if k == "window_result" and run:
                win_res.add((run, slug))
        if k == "flatten" and run and slug and e.get("ok") and e.get("result") == "sent":
            flat_rs.add((run, slug))

    makers = []
    for r in fills_raw:
        if r.get("kind") != "fill" or r.get("exit") or kpi.is_ghost(r):
            continue
        if (r["run"], r["slug"]) in flat_rs and (r["run"], r["slug"]) not in win_res:
            continue
        up = win_up.get(r["slug"])
        if up is None:
            continue
        s = 1.0 if r["side"] == "bid" else -1.0
        settle_c = 100.0 * s * ((1.0 if up else 0.0) - float(r["price"]))
        marks = marks_by_fid.get(r["fid"], {})
        m5 = None if r.get("t_src") == "estimated" else marks.get("5")
        tr60 = lf.trend_60s(books, r["slug"], float(r["t"]))
        makers.append({
            "slug": r["slug"],
            "run": r["run"],
            "regime": lf.REGIME_MAP.get(r["run"], "?"),
            "qty": float(r["qty"]),
            "s": s,
            "price": float(r["price"]),
            "q0": float(r["queue_at_quote"]),
            "ttc": float(r["t_to_close"]),
            "idx_k_bp_al": s * float(r["spot_to_k_bp"]),
            "tr60_al": None if tr60 is None else s * tr60 * 100.0,
            "settle_c": settle_c,
            "m5_c": m5,
        })

    slugs = sorted({x["slug"] for x in makers})
    smap = {sl: i for i, sl in enumerate(slugs)}
    wid = np.array([smap[x["slug"]] for x in makers])
    y_set = np.array([x["settle_c"] for x in makers])
    y_5 = np.array([x["m5_c"] if x["m5_c"] is not None else np.nan for x in makers])
    ok5 = np.isfinite(y_5)

    print("=== 1. LIVE SETTLED CANDIDATE CHANGES (n=295 fills, G=36 windows) ===")
    for name, fn in [
        ("Skip q0 <= 300", lambda x: x["q0"] > 300.0),
        ("Skip q0 == 0", lambda x: x["q0"] > 0.0),
        ("Skip ttc < 60s", lambda x: x["ttc"] >= 60.0),
        ("Skip ttc >= 240s (first 60s)", lambda x: x["ttc"] < 240.0),
        ("First 60s idx_k < 0 + trend3c", lambda x: (x["tr60_al"] > -3.0) if x["tr60_al"] is not None else (x["idx_k_bp_al"] >= 0)),
        ("Simple idx_k + trend60", lambda x: (x["idx_k_bp_al"] / 15.0 + (0.0 if x["tr60_al"] is None else x["tr60_al"] / 4.0)) > -0.3),
        ("Skip idx_k < 0", lambda x: x["idx_k_bp_al"] >= 0.0),
    ]:
        km = np.array([fn(x) for x in makers], dtype=bool)
        ls = w1f.cluster_lift_ci(y_set, km, wid)
        l5 = w1f.cluster_lift_ci(y_5[ok5], km[ok5], wid[ok5])
        print(
            f"  {name:<32} | kept {km.sum():>3}/295 ({100*km.mean():>4.1f}%) | "
            f"5s lift {l5['lift']:>+5.2f} [{l5['lo']:>+5.2f},{l5['hi']:>+5.2f}] | "
            f"settle lift {ls['lift']:>+5.2f} [{ls['lo']:>+5.2f},{ls['hi']:>+5.2f}]"
        )

    # First 60s breakdown
    early = [x for x in makers if x["ttc"] >= 240.0]
    print(f"\n  First 60s (ttc >= 240s, n={len(early)}/{len({x['slug'] for x in early})}w):")
    for lbl, sub in [
        ("idx_k < 0", [x for x in early if x["idx_k_bp_al"] < 0]),
        ("idx_k >= 0", [x for x in early if x["idx_k_bp_al"] >= 0]),
    ]:
        c5 = kpi.ratio_ci([(x["slug"], x["qty"] * x["m5_c"], x["qty"]) for x in sub if x["m5_c"] is not None])
        cs = kpi.ratio_ci([(x["slug"], x["qty"] * x["settle_c"], x["qty"]) for x in sub])
        print(f"    {lbl:<12} n={len(sub)}/{cs['n_clusters']}w | 5s={c5['value']:+.2f} [{c5['lo']:+.2f},{c5['hi']:+.2f}] | settle={cs['value']:+.2f} [{cs['lo']:+.2f},{cs['hi']:+.2f}]")

    return makers


def check_pop_q0():
    """Check own_sz (touch depth on quote side) on Dec 6-7 population OOS."""
    markets = fom.load_markets(fom.DATA)
    tns = fom.load_tns(fom.DATA)
    books = fom.load_books(fom.DATA)
    prints = fom.load_prints(fom.DATA)
    ticker = fom.load_ticker(fom.DATA)
    idx = fom.load_index(fom.DATA)
    ctx = fom.build_ctx(books, ticker, idx, prints, tns)
    ev, _ = fom.build_population(tns, prints, books, markets)
    feat = fom.featurize(ev, ctx)
    D = fom.assemble(feat)
    band = fom.band_mask(D, *fom.BANDS["primary"]) & D["labs"] & D["ok_core"]
    # own_sz_log = log1p(own_sz)
    own_sz = np.expm1(D["X"][:, D["cols"]["own_sz_log"]])
    settle = D["settle"]
    m30 = D["m30"]
    wid = fom._relabel(D["ws"][band])
    s_b = settle[band]
    m_b = m30[band]
    osz_b = own_sz[band]
    fin30 = np.isfinite(m_b)
    print(f"\n=== 2. POPULATION CHECK ON QUEUE / OWN-SIDE TOUCH DEPTH (n={band.sum():,}, G={int(wid.max())+1}) ===")
    for lbl, mask in [
        ("own_sz <= 300", osz_b <= 300),
        ("own_sz > 300", osz_b > 300),
        ("own_sz <= 100", osz_b <= 100),
    ]:
        cs = kpi.ratio_ci([(str(int(w)), float(v), 1.0) for w, v in zip(wid[mask], s_b[mask], strict=True)])
        cm = kpi.ratio_ci([(str(int(w)), float(v), 1.0) for w, v in zip(wid[mask & fin30], m_b[mask & fin30], strict=True)])
        print(f"  {lbl:<16} n={mask.sum():>6} ({100*mask.mean():>4.1f}%) | 30s={cm['value']:+.2f} [{cm['lo']:+.2f},{cm['hi']:+.2f}] | settle={cs['value']:+.2f} [{cs['lo']:+.2f},{cs['hi']:+.2f}]")


def check_power(makers: list[dict]):
    """Compute window-level stats and power calculations via analytics/power.py."""
    by_w = defaultdict(lambda: {"qty": 0.0, "pnl_usd": 0.0, "net_q": 0.0, "regime": ""})
    for x in makers:
        w = by_w[x["slug"]]
        w["qty"] += x["qty"]
        w["pnl_usd"] += x["qty"] * x["settle_c"] / 100.0
        w["net_q"] += x["s"] * x["qty"]
        w["regime"] = x["regime"]

    all_w = list(by_w.values())
    r3_w = [w for w in all_w if w["regime"].startswith("R3")]

    print("\n=== 3. EMPIRICAL WINDOW VARIANCE & POWER CALCULATIONS (analytics/power.py) ===")
    for lbl, ws in [("All settled (36w)", all_w), ("R3_trend regime (17w)", r3_w)]:
        c_bar = float(np.mean([w["qty"] for w in ws]))
        abs_q_bar = float(np.mean([abs(w["net_q"]) for w in ws]))
        pnl_sd_c = float(np.std([w["pnl_usd"] * 100.0 for w in ws], ddof=1))
        # Also per-contract weighted SD residual
        theta = sum(w["pnl_usd"] * 100.0 for w in ws) / sum(w["qty"] for w in ws)
        resid_sd_c = float(np.std([w["pnl_usd"] * 100.0 - theta * w["qty"] for w in ws], ddof=1))
        print(f"  {lbl}: contracts/win={c_bar:.2f}, |q_end|/win={abs_q_bar:.2f}, sd(pnl_w)={pnl_sd_c:.1f}c (${pnl_sd_c/100:.2f}), sd(resid_w)={resid_sd_c:.1f}c")

    # Use R3 parameters: c_bar ~ 10.1 (or 7.3 under guard), |q_end| ~ 3.2 (or 5.9 fills / ~2.5 leftovers)
    # analytics.power.windows_needed returns single-sample N; 2-arm A/B needs 2 * 2 * N = 4 * N total windows
    # because Var(mean_B - mean_A) = 2 * var / N_per_arm and total windows = 2 * N_per_arm = 4 * N_1sample.
    z = float(norm.ppf(0.975) + norm.ppf(0.80))
    r3_c = float(np.mean([w["qty"] for w in r3_w]))
    r3_q = float(np.mean([abs(w["net_q"]) for w in r3_w]))
    r3_sd_c = float(np.std([w["pnl_usd"] * 100.0 for w in r3_w], ddof=1))
    print(f"\n  Power table at R3 live parameters (C={r3_c:.1f} contracts/w, |q_end|={r3_q:.2f}, empirical sd_w={r3_sd_c:.1f}c vs binomial 50*q={50*r3_q:.1f}c):")
    print(f"  {'Effect (c/contract)':>20} | {'1-arm N (power.py)':>18} | {'A/B total (power.py)':>20} | {'A/B total (emp sd_w)':>20}")
    print("  " + "-" * 86)
    for e_c in (1.0, 2.0, 3.0, 5.0):
        n_1arm = windows_needed(e_c / 100.0, r3_c, r3_q)
        n_ab_bin = 4.0 * n_1arm
        n_ab_emp = 4.0 * (z * r3_sd_c / (e_c * r3_c)) ** 2
        print(f"  {e_c:>19.1f}c | {n_1arm:>18.0f} | {n_ab_bin:>20.0f} | {n_ab_emp:>20.0f}")


def main():
    makers = check_live_levers()
    check_pop_q0()
    check_power(makers)


if __name__ == "__main__":
    main()
