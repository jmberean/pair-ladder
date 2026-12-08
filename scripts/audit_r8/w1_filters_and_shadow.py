"""W1 Part 3: Out-of-sample filter re-ranking (exact matched skip), all live fills, and shadow ladder.

Read-only on data/. Reuses data loaders and feature builder from scripts/fill_outcome_model.py
while fixing `_quantile_keep` threshold drift (exact per-block test skip quantile) and
adding `idx_k_z + trend60` and `logit_edge = p_logit - implied`.

Also evaluates all candidate filters on:
  - ALL live maker fills through 85164 (splitting R3 Arm A where trend_guard was off vs all settled)
  - ALL live shadow_fill records (size=1.0) in data/live_us/live/shadow_*.jsonl.
"""

from __future__ import annotations

import json
import math
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import fill_outcome_model as fom  # noqa: E402
from strategy.live import kpi  # noqa: E402

LIVE = ROOT / "data" / "live_us" / "live"
BOOKS = ROOT / "data" / "us" / "btc-5m" / "books"
MARKETS = ROOT / "data" / "us" / "btc-5m" / "markets"
SKIP_RATES = (0.10, 0.25, 0.50)


def matched_keep(test_scores: np.ndarray, skip_frac: float) -> np.ndarray:
    """Keep top (1 - skip_frac) of test_scores, matching exact skip rate per block."""
    n = len(test_scores)
    if n == 0:
        return np.zeros(0, dtype=bool)
    k_skip = int(round(skip_frac * n))
    if k_skip <= 0:
        return np.ones(n, dtype=bool)
    if k_skip >= n:
        return np.zeros(n, dtype=bool)
    order = np.argsort(test_scores, kind="mergesort")
    keep = np.ones(n, dtype=bool)
    keep[order[:k_skip]] = False
    return keep


def cluster_lift_ci(settle: np.ndarray, keep: np.ndarray, wid: np.ndarray) -> dict:
    """Kept mean minus baseline mean, window-clustered linearised SE (G-1 df)."""
    wid_r = fom._relabel(wid)
    G = int(wid_r.max()) + 1
    N = float(len(settle))
    K = float(keep.sum())
    if K == 0 or N == 0 or G < 2:
        return {"skip_pct": 100.0, "base": None, "kept": None, "lift": None, "lo": None, "hi": None}
    m_base = float(settle.mean())
    m_kept = float(settle[keep].mean())
    # Linearised diff: m_kept - m_base = sum(k*y)/sum(k) - sum(y)/N
    u = (keep * settle - m_kept * keep) / K - (settle - m_base) / N
    U = np.bincount(wid_r, weights=u, minlength=G)
    se = math.sqrt(G / (G - 1) * float(np.sum(U**2)))
    tc = float(stats.t.ppf(0.975, G - 1))
    diff = m_kept - m_base
    return {
        "skip_pct": round(100.0 * (1.0 - K / N), 2),
        "kept_n": int(K),
        "base": m_base,
        "kept": m_kept,
        "lift": diff,
        "lo": diff - tc * se,
        "hi": diff + tc * se,
        "G": G,
    }


def eval_population_oos():
    t0 = time.time()
    print("Loading population data (Dec 6-7) via fill_outcome_model loaders...", flush=True)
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
    print(f"Loaded population: {D['X'].shape[0]} rows ({time.time() - t0:.1f}s)", flush=True)

    band = fom.band_mask(D, *fom.BANDS["primary"]) & D["labs"]
    blocks = fom.make_blocks(D, band)
    rng = np.random.default_rng(fom.SEED)

    scorers = [
        "trend60_al",
        "idx_k_z_al",
        "idx_plus_trend_z",
        "price_rule",
        "logit_win_full",
        "logit_win_live",
        "logit_edge_live",
        "ridge_pnl_live",
        "random",
    ]
    pool = {s: {"score": [], "keep_matched": {q: [] for q in SKIP_RATES}, "keep_drift": {q: [] for q in SKIP_RATES}} for s in scorers}
    trend_fixed_keep = []
    common = {"settle": [], "win": [], "wid": [], "block": [], "implied": []}

    cols_full = [D["cols"][c] for c in fom.FEATS]
    cols_live = [D["cols"][c] for c in fom.CORE]
    idx_iz = D["cols"]["idx_k_z_al"]
    idx_tr = D["cols"]["trend60_al"]

    for bi, bl in enumerate(blocks):
        tr_f, tr_l, te = bl["train_full"], bl["train_live"], bl["test"]
        n_tr, n_te = int(tr_f.sum()), int(te.sum())
        if n_tr < fom.MIN_TRAIN or n_te < fom.MIN_TEST:
            continue
        common["settle"].append(D["settle"][te])
        common["win"].append(D["win"][te])
        common["wid"].append(D["ws"][te])
        common["block"].append(np.full(n_te, bi))
        common["implied"].append(D["implied"][te])

        iz_tr, iz_te = D["X"][tr_l, idx_iz], D["X"][te, idx_iz]
        tr60_tr, tr60_te = D["X"][tr_l, idx_tr], D["X"][te, idx_tr]
        imp_tr, imp_te = D["implied"][tr_l], D["implied"][te]

        # Standardised linear sum fitted on train block (no lookahead)
        iz_std_tr = (iz_tr - iz_tr.mean()) / (iz_tr.std() + 1e-9)
        tr_std_tr = (tr60_tr - tr60_tr.mean()) / (tr60_tr.std() + 1e-9)
        iz_std_te = (iz_te - iz_tr.mean()) / (iz_tr.std() + 1e-9)
        tr_std_te = (tr60_te - tr60_tr.mean()) / (tr60_tr.std() + 1e-9)
        comb_tr = iz_std_tr + tr_std_tr
        comb_te = iz_std_te + tr_std_te

        # Fit models
        m_lf = fom.fit_logit(D["X"][tr_f][:, cols_full], D["win"][tr_f], 1e-3)
        s_lf_tr, s_lf_te = fom.pred_logit(m_lf, D["X"][tr_f][:, cols_full]), fom.pred_logit(m_lf, D["X"][te][:, cols_full])

        m_ll = fom.fit_logit(D["X"][tr_l][:, cols_live], D["win"][tr_l], 1e-3)
        s_ll_tr, s_ll_te = fom.pred_logit(m_ll, D["X"][tr_l][:, cols_live]), fom.pred_logit(m_ll, D["X"][te][:, cols_live])

        p_ll_tr = 1.0 / (1.0 + np.exp(-s_ll_tr))
        p_ll_te = 1.0 / (1.0 + np.exp(-s_ll_te))
        edge_tr = p_ll_tr - imp_tr
        edge_te = p_ll_te - imp_te

        m_rl = fom.fit_ridge(D["X"][tr_l][:, cols_live], D["settle"][tr_l], 1e-3)
        X_tr_l = D["X"][tr_l][:, cols_live]
        X_te_l = D["X"][te][:, cols_live]
        s_rl_tr = (X_tr_l - m_rl["mu"]) / m_rl["sd"] @ m_rl["w"][1:] + m_rl["w"][0]
        s_rl_te = (X_te_l - m_rl["mu"]) / m_rl["sd"] @ m_rl["w"][1:] + m_rl["w"][0]

        rnd_te = rng.random(n_te)
        scores_map = {
            "trend60_al": (tr60_tr, tr60_te),
            "idx_k_z_al": (iz_tr, iz_te),
            "idx_plus_trend_z": (comb_tr, comb_te),
            "price_rule": (imp_tr, imp_te),
            "logit_win_full": (s_lf_tr, s_lf_te),
            "logit_win_live": (s_ll_tr, s_ll_te),
            "logit_edge_live": (edge_tr, edge_te),
            "ridge_pnl_live": (s_rl_tr, s_rl_te),
            "random": (rng.random(len(tr_l)), rnd_te),
        }
        for name, (str_v, ste_v) in scores_map.items():
            pool[name]["score"].append(ste_v)
            for q in SKIP_RATES:
                pool[name]["keep_matched"][q].append(matched_keep(ste_v, q))
                pool[name]["keep_drift"][q].append(ste_v >= np.quantile(str_v, q))
        trend_fixed_keep.append(tr60_te > -fom.TREND_RULE_C)

    cat = {k: np.concatenate(v) for k, v in common.items()}
    settle = cat["settle"]
    wid = fom._relabel(cat["wid"])
    m30_all = np.concatenate([D["m30"][bl["test"]] for bl in blocks if int(bl["train_full"].sum()) >= fom.MIN_TRAIN and int(bl["test"].sum()) >= fom.MIN_TEST])
    print("\n=== 1. POPULATION OOS FILTER RE-RANKING (Primary Band 0.2..0.4, t_left > 60s) ===")
    print(f"Pooled OOS: n={len(settle):,} fills across G={int(wid.max())+1} windows (6 blocks), base={settle.mean():+.3f}c")

    print("\n-- A) Threshold-Drift Bug Check vs Exact Matched 25% Per-Block Skip --")
    print(f"{'Scorer':<20} | {'Drift skip%':>11} {'Drift lift':>22} | {'Exact skip%':>11} {'Matched 25% lift [95% CI]':>28} | {'vs trend60_al [95% CI]':>26}")
    print("-" * 128)
    k_trend_25 = np.concatenate(pool["trend60_al"]["keep_matched"][0.25])
    for name in scorers:
        kd = np.concatenate(pool[name]["keep_drift"][0.25])
        km = np.concatenate(pool[name]["keep_matched"][0.25])
        ed = cluster_lift_ci(settle, kd, wid)
        em = cluster_lift_ci(settle, km, wid)
        pe = fom.paired_econ(settle, km, k_trend_25, wid) if name != "trend60_al" else None
        pe_s = "-" if pe is None else f"{pe['diff_c_per_fill']:+.2f} [{pe['diff_c_per_fill_ci'][0]:+.2f},{pe['diff_c_per_fill_ci'][1]:+.2f}]"
        print(
            f"{name:<20} | {ed['skip_pct']:>10.1f}% {ed['lift']:>+6.2f} [{ed['lo']:+.2f},{ed['hi']:+.2f}] | "
            f"{em['skip_pct']:>10.1f}% {em['lift']:>+6.2f} [{em['lo']:+.2f},{em['hi']:+.2f}] | {pe_s:>26}"
        )

    # Check 30s markout lift & within-price-quintile 25% skip (strips Dec 6-7 FLB drift!)
    print("\n-- A2) De-Confounding Check: 30s Markout Lift & Within-Price-Quintile 25% Skip --")
    fin30 = np.isfinite(m30_all)
    imp_all = cat["implied"]
    bl_all = cat["block"]
    print(f"  Base m30 (n={int(fin30.sum()):,}): {m30_all[fin30].mean():+.3f}c")
    print(f"{'Scorer':<20} | {'Uncond 25% m30 lift [95%CI]':>28} | {'Within-Px 25% Settle lift':>28} | {'Within-Px 25% m30 lift':>26}")
    print("-" * 112)
    for name in ("trend60_al", "idx_k_z_al", "idx_plus_trend_z", "price_rule", "logit_win_live", "ridge_pnl_live"):
        km = np.concatenate(pool[name]["keep_matched"][0.25])
        em30 = cluster_lift_ci(m30_all[fin30], km[fin30], wid[fin30])
        # Build within-price-quintile 25% skip per block
        sc_all = np.concatenate(pool[name]["score"])
        kwp = np.ones(len(settle), dtype=bool)
        for bi in np.unique(bl_all):
            mb = bl_all == bi
            qedges = np.quantile(imp_all[mb], [0, 0.2, 0.4, 0.6, 0.8, 1.0])
            for qi in range(5):
                lo_e, hi_e = qedges[qi], qedges[qi + 1]
                mq = mb & (imp_all >= lo_e) & ((imp_all <= hi_e) if qi == 4 else (imp_all < hi_e))
                idx_mq = np.flatnonzero(mq)
                if idx_mq.size:
                    kwp[idx_mq] = matched_keep(sc_all[idx_mq], 0.25)
        ewp_s = cluster_lift_ci(settle, kwp, wid)
        ewp_m = cluster_lift_ci(m30_all[fin30], kwp[fin30], wid[fin30])
        print(
            f"{name:<20} | {em30['lift']:>+6.2f} [{em30['lo']:>+6.2f},{em30['hi']:>+6.2f}]     | "
            f"{ewp_s['lift']:>+6.2f} [{ewp_s['lo']:>+6.2f},{ewp_s['hi']:>+6.2f}]     | "
            f"{ewp_m['lift']:>+6.2f} [{ewp_m['lo']:>+6.2f},{ewp_m['hi']:>+6.2f}]"
        )

    # Also check matched 10% and 50% and trend_fixed (-3c)
    ktf = np.concatenate(trend_fixed_keep)
    etf = cluster_lift_ci(settle, ktf, wid)
    print(f"\n  trend_fixed (>-3.0c): skip={etf['skip_pct']:.1f}%, kept={etf['kept']:+.3f}c, lift={etf['lift']:+.3f} [{etf['lo']:+.2f},{etf['hi']:+.2f}]")
    # Compare idx_plus_trend_z matched to trend_fixed's exact skip rate per block!
    k_comb_match_tf = []
    for i, tf_b in enumerate(trend_fixed_keep):
        skip_b = 1.0 - tf_b.mean()
        k_comb_match_tf.append(matched_keep(pool["idx_plus_trend_z"]["score"][i], skip_b))
    k_cmt = np.concatenate(k_comb_match_tf)
    ecmt = cluster_lift_ci(settle, k_cmt, wid)
    pe_cmt = fom.paired_econ(settle, k_cmt, ktf, wid)
    print(f"  idx_plus_trend_z @ matched {ecmt['skip_pct']:.1f}%: kept={ecmt['kept']:+.3f}c, lift={ecmt['lift']:+.3f} [{ecmt['lo']:+.2f},{ecmt['hi']:+.2f}] | vs trend_fixed: {pe_cmt['diff_c_per_fill']:+.2f} [{pe_cmt['diff_c_per_fill_ci'][0]:+.2f},{pe_cmt['diff_c_per_fill_ci'][1]:+.2f}]")

    print("\n-- B) Matched 10% and 50% Skip Lift (c/fill [95% CI]) --")
    for name in ("idx_plus_trend_z", "idx_k_z_al", "trend60_al", "price_rule", "logit_win_live", "ridge_pnl_live"):
        e10 = cluster_lift_ci(settle, np.concatenate(pool[name]["keep_matched"][0.10]), wid)
        e50 = cluster_lift_ci(settle, np.concatenate(pool[name]["keep_matched"][0.50]), wid)
        print(f"  {name:<20} | 10%: {e10['lift']:>+5.2f} [{e10['lo']:>+5.2f},{e10['hi']:>+5.2f}] | 50%: {e50['lift']:>+5.2f} [{e50['lo']:>+5.2f},{e50['hi']:>+5.2f}]")

    # Fit frozen logit_win_live & norm stats before first live window (2026-12-07 15:35 UTC)
    cut_live_ms = 1796657700 * 1000
    tr_frozen = band & D["ok_core"] & (D["we_ms"] <= cut_live_ms)
    m_frozen = fom.fit_logit(D["X"][tr_frozen][:, cols_live], D["win"][tr_frozen], 1e-3)
    iz_tr_fr = D["X"][tr_frozen, idx_iz]
    tr_tr_fr = D["X"][tr_frozen, idx_tr]
    frozen_stats = {
        "m_logit": m_frozen,
        "cols_live": cols_live,
        "iz_mu": float(iz_tr_fr.mean()),
        "iz_sd": float(iz_tr_fr.std()),
        "tr_mu": float(tr_tr_fr.mean()),
        "tr_sd": float(tr_tr_fr.std()),
        "ctx": ctx,
        "markets": markets,
    }
    return frozen_stats


def eval_live_filters(frozen: dict):
    """Evaluate candidate rules on ALL live maker fills through 85164 (settled windows)."""
    from scripts.audit_r8 import w1_live_fills as lf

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
    win_arm = {}
    win_res = set()
    flat_rs = set()
    for e in events:
        k, run, slug = e.get("kind"), e.get("run"), e.get("slug")
        if k == "window" and run and slug and e.get("ab_arm"):
            win_arm[(run, slug)] = e["ab_arm"]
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
        is_flat = (r["run"], r["slug"]) in flat_rs and (r["run"], r["slug"]) not in win_res
        if is_flat:
            continue
        up = win_up.get(r["slug"])
        if up is None:
            continue
        s = 1.0 if r["side"] == "bid" else -1.0
        settle_c = 100.0 * s * ((1.0 if up else 0.0) - float(r["price"]))
        t = float(r["t"])
        slug = r["slug"]
        tr60 = lf.trend_60s(books, slug, t)
        tr60_al = None if tr60 is None else s * tr60 * 100.0
        idx_k_bp_al = s * float(r["spot_to_k_bp"])
        imp = float(r["price"]) if s > 0 else (1.0 - float(r["price"]))
        ws = r.get("window_start")
        arm = win_arm.get((r["run"], slug), "B" if (ws is not None and int(ws) // 300 % 2 == 1) else "A")
        regime = lf.REGIME_MAP.get(r["run"], "?")
        marks = marks_by_fid.get(r["fid"], {})
        m5 = None if r.get("t_src") == "estimated" else marks.get("5")
        makers.append({
            "slug": slug,
            "run": r["run"],
            "regime": regime,
            "arm": arm,
            "qty": float(r["qty"]),
            "price": float(r["price"]),
            "s": s,
            "imp": imp,
            "t_to_close": float(r["t_to_close"]),
            "tr60_al": tr60_al,
            "idx_k_bp_al": idx_k_bp_al,
            "settle_c": settle_c,
            "m5_c": m5,
            "in_band": 0.20 <= abs(float(r["price"]) - 0.5) <= 0.40,
        })

    print(f"\n=== 2. ALL LIVE SETTLED MAKER FILLS THROUGH 85164 (n={len(makers)}, G={len({x['slug'] for x in makers})}) ===")

    def eval_rule(name: str, sub: list[dict], pred_fn):
        kept = [x for x in sub if pred_fn(x)]
        skip = [x for x in sub if not pred_fn(x)]
        if not sub:
            return
        kept_ci = kpi.ratio_ci([(x["slug"], x["qty"] * x["settle_c"], x["qty"]) for x in kept])
        skip_ci = kpi.ratio_ci([(x["slug"], x["qty"] * x["settle_c"], x["qty"]) for x in skip])
        # Cluster-t lift (kept - all)
        y = np.array([x["settle_c"] for x in sub])
        k_mask = np.array([pred_fn(x) for x in sub], dtype=bool)
        slugs = sorted({x["slug"] for x in sub})
        s_map = {sl: i for i, sl in enumerate(slugs)}
        wid = np.array([s_map[x["slug"]] for x in sub])
        lift = cluster_lift_ci(y, k_mask, wid)
        m5_kept = kpi.ratio_ci([(x["slug"], x["qty"] * x["m5_c"], x["qty"]) for x in kept if x["m5_c"] is not None])
        m5_skip = kpi.ratio_ci([(x["slug"], x["qty"] * x["m5_c"], x["qty"]) for x in skip if x["m5_c"] is not None])
        print(
            f"  {name:<36} | kept {len(kept):>3}/{len(sub):<3} ({100*len(kept)/len(sub):>4.1f}%) | "
            f"skip {skip_ci['value'] if skip_ci['value'] is not None else float('nan'):>+5.1f}c vs kept {kept_ci['value'] if kept_ci['value'] is not None else float('nan'):>+5.1f}c | "
            f"lift {lift['lift']:>+5.2f} [{lift['lo']:>+5.1f},{lift['hi']:>+5.1f}] | "
            f"5s skip/kept {m5_skip['value'] if m5_skip['value'] is not None else float('nan'):>+4.2f}/{m5_kept['value'] if m5_kept['value'] is not None else float('nan'):>+4.2f}"
        )

    for grp_name, sub in [
        ("ALL SETTLED (36w, note R3-B had guard)", makers),
        ("PRE-GUARD + R3-A (27w, no trend_guard)", [x for x in makers if not (x["regime"].startswith("R3") and x["arm"] == "B")]),
    ]:
        print(f"\n  Cohort: {grp_name}")
        eval_rule("R_trend3c (skip tr60_al <= -3c)", sub, lambda x: x["tr60_al"] is None or x["tr60_al"] > -3.0)
        eval_rule("R_trend3c_or_early_k (0..60s K<0)", sub, lambda x: (x["tr60_al"] > -3.0) if x["tr60_al"] is not None else (x["idx_k_bp_al"] >= 0))
        eval_rule("R_idx_k_neg (skip idx_k_bp < 0)", sub, lambda x: x["idx_k_bp_al"] >= 0.0)
        eval_rule("R_idx_plus_trend (simple sum)", sub, lambda x: (x["idx_k_bp_al"] / 15.0 + (0.0 if x["tr60_al"] is None else x["tr60_al"] / 4.0)) > -0.3)
        eval_rule("R_fav_side (imp >= 0.50)", sub, lambda x: x["imp"] >= 0.50)
        eval_rule("R_no_early_60s (skip ttc >= 240s)", sub, lambda x: x["t_to_close"] < 240.0)
        eval_rule("R_no_late_60s (skip ttc < 60s)", sub, lambda x: x["t_to_close"] >= 60.0)
        eval_rule("R_tleft_cond_fav (ttc<60 -> fav only)", sub, lambda x: (x["t_to_close"] >= 60.0) or (x["imp"] >= 0.50))


def eval_shadow_ladder():
    """Analyze shadow_*.jsonl (size=1.0) across all runs through 85164."""
    files = sorted(LIVE.glob("shadow_*.jsonl"))
    rows = []
    for p in files:
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))

    marks: dict[str, dict[str, float]] = defaultdict(dict)
    for r in rows:
        if r.get("kind") == "mark":
            h = r["h"]
            if kpi.mark_timely(h, r.get("lag_s"), at_h=r.get("at_h"), mid_age_s=r.get("mid_age_s")):
                marks[r["id"]][h] = float(r["cents"])

    # Load market outcomes for shadow windows that didn't have settle mark logged
    mkt_files = sorted(MARKETS.glob("date=2026-12-0[78]/*.parquet"))
    up_won = {}
    if mkt_files:
        df_m = pl.concat([pl.read_parquet(f).select("slug", "up_won") for f in mkt_files], how="diagonal_relaxed").filter(pl.col("up_won").is_not_null())
        up_won = {r["slug"]: bool(r["up_won"]) for r in df_m.iter_rows(named=True)}

    # Load books for 60s trend on shadow fills
    from scripts.audit_r8 import w1_live_fills as lf
    decisions = lf.read_jsonl("decisions_*.jsonl")
    books, _ = lf.load_books_merged(decisions)

    sf = [r for r in rows if r.get("kind") == "shadow_fill" and float(r.get("size", 0)) == 1.0]
    for f in sf:
        f["marks"] = dict(marks.get(f["sid"], {}))
        s = 1.0 if f["side"] == "bid" else -1.0
        f["s"] = s
        if "settle" not in f["marks"] and f["slug"] in up_won:
            u = 1.0 if up_won[f["slug"]] else 0.0
            f["marks"]["settle"] = round(100.0 * s * (u - float(f["price"])), 4)
        tr60 = lf.trend_60s(books, f["slug"], float(f["t"]))
        f["tr60_al"] = None if tr60 is None else s * tr60 * 100.0
        f["idx_k_bp_al"] = None if f.get("spot_to_k_bp") is None else s * float(f["spot_to_k_bp"])
        f["imp"] = float(f["price"]) if s > 0 else (1.0 - float(f["price"]))

    print(f"\n=== 3. SHADOW LADDER AUDIT (size=1.0, n={len(sf):,}, windows={len({r['slug'] for r in sf})}) ===")
    for label, sub in [
        ("touch k=0, blocked=='quoting'", [f for f in sf if f["anchor"] == "touch" and f["offset"] == 0 and f.get("blocked") == "quoting"]),
        ("touch k=1, blocked=='quoting'", [f for f in sf if f["anchor"] == "touch" and f["offset"] == 1 and f.get("blocked") == "quoting"]),
        ("fair k=1, blocked=='quoting'", [f for f in sf if f["anchor"] == "fair" and f["offset"] == 1 and f.get("blocked") == "quoting"]),
        ("res k=1, blocked=='quoting'", [f for f in sf if f["anchor"] == "reservation" and f["offset"] == 1 and f.get("blocked") == "quoting"]),
        ("fair k=1, ALL (incl blocked)", [f for f in sf if f["anchor"] == "fair" and f["offset"] == 1]),
        ("fair k=1, blocked='ask/bid blocked' (R3)", [f for f in sf if f["anchor"] == "fair" and f["offset"] == 1 and f.get("blocked") in ("ask blocked", "bid blocked")]),
    ]:
        if not sub:
            continue
        c1 = kpi.ratio_ci([(f["slug"], f["qty"] * f["marks"]["1"], f["qty"]) for f in sub if "1" in f["marks"]])
        c5 = kpi.ratio_ci([(f["slug"], f["qty"] * f["marks"]["5"], f["qty"]) for f in sub if "5" in f["marks"]])
        c30 = kpi.ratio_ci([(f["slug"], f["qty"] * f["marks"]["30"], f["qty"]) for f in sub if "30" in f["marks"]])
        cs = kpi.ratio_ci([(f["slug"], f["qty"] * f["marks"]["settle"], f["qty"]) for f in sub if "settle" in f["marks"]])
        print(
            f"  {label:<42} n={len(sub):>5}/{cs['n_clusters']:>2}w | "
            f"1s={c1['value']:+.2f} | 5s={c5['value']:+.2f} [{c5['lo']:+.2f},{c5['hi']:+.2f}] | "
            f"30s={c30['value']:+.2f} | settle={cs['value']:+.2f} [{cs['lo']:+.2f},{cs['hi']:+.2f}]"
        )

    # Evaluate filters on shadow fair k=1 (and touch k=0) while quoting!
    for slot_lbl, base in [
        ("Shadow fair k=1 (quoting)", [f for f in sf if f["anchor"] == "fair" and f["offset"] == 1 and f.get("blocked") == "quoting" and "settle" in f["marks"]]),
        ("Shadow touch k=0 (quoting, in-band)", [f for f in sf if f["anchor"] == "touch" and f["offset"] == 0 and f.get("blocked") == "quoting" and "settle" in f["marks"] and 0.2 <= abs(f["price"]-0.5) <= 0.4]),
    ]:
        if not base:
            continue
        print(f"\n  Filter effects on {slot_lbl} (n={len(base)}, G={len({f['slug'] for f in base})}, base 5s={kpi.ratio_ci([(f['slug'], f['qty']*f['marks']['5'], f['qty']) for f in base if '5' in f['marks']])['value']:+.2f}c, settle={kpi.ratio_ci([(f['slug'], f['qty']*f['marks']['settle'], f['qty']) for f in base])['value']:+.2f}c):")
        slugs = sorted({f["slug"] for f in base})
        smap = {sl: i for i, sl in enumerate(slugs)}
        wid = np.array([smap[f["slug"]] for f in base])
        y_set = np.array([f["marks"]["settle"] for f in base])
        y_5 = np.array([f["marks"].get("5", np.nan) for f in base])
        for rname, fn in [
            ("trend3c (tr60_al > -3c)", lambda f: f["tr60_al"] is None or f["tr60_al"] > -3.0),
            ("idx_k >= 0", lambda f: f["idx_k_bp_al"] is None or f["idx_k_bp_al"] >= 0.0),
            ("fav_side (imp >= 0.50)", lambda f: f["imp"] >= 0.50),
            ("no_early_60s (ttc < 240)", lambda f: f.get("t_to_close", 0) < 240.0),
        ]:
            km = np.array([fn(f) for f in base], dtype=bool)
            ls = cluster_lift_ci(y_set, km, wid)
            ok5 = np.isfinite(y_5)
            l5 = cluster_lift_ci(y_5[ok5], km[ok5], wid[ok5])
            print(f"    {rname:<28} kept {km.sum():>4}/{len(base)} ({100*km.mean():>4.1f}%) | 5s lift {l5['lift']:>+5.2f} [{l5['lo']:>+5.2f},{l5['hi']:>+5.2f}] | settle lift {ls['lift']:>+5.2f} [{ls['lo']:>+5.2f},{ls['hi']:>+5.2f}]")


def main():
    frozen = eval_population_oos()
    eval_live_filters(frozen)
    eval_shadow_ladder()


if __name__ == "__main__":
    main()
