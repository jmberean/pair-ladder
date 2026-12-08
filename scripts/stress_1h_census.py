"""Stress test of the Polymarket US 1h maker census.

XRP 1h and ETH 1h are the targets; SOL 1h and BTC 1h are the controls.

Reads trading days 2026-11-22 to 2026-12-06 only (their Time & Sales files, and the settled
records of the 358 windows from Nov 22 00:00 to Dec 6 22:00 UTC). The 1h prints and books
partitions start on Dec 7, so every side is tick-rule inferred (checked before the run). Maker
P&L is gross to resolution, in cents per contract, as in census/us_census.py. Intervals are
window-clustered cluster-t with G - 1 df (census/stats.py), G = 358 windows, zeros included.

Writes reports/stress_1h_census.json only.

  .venv/bin/python scripts/stress_1h_census.py [--json reports/stress_1h_census.json]
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import polars as pl

from census import us_census
from census.maker_census import CensusParams, prepare_markets, target_filter
from census.stats import cluster_t_ratio
from census.us_data import day_bounds, day_loader
from config import loader
from config.loader import Product
from recorder.tns import trading_day_of

ROOT = Path(__file__).resolve().parents[1]
FIRST_DAY = date(2026, 11, 22)
LAST_DAY = date(2026, 12, 6)
DAYS = [(FIRST_DAY + timedelta(days=i)).isoformat()
        for i in range((LAST_DAY - FIRST_DAY).days + 1)]
WIN_LO = int(datetime(2026, 11, 22, tzinfo=UTC).timestamp())
WIN_HI = day_bounds(LAST_DAY.isoformat())[1]  # 17:00 ET on Dec 6 = end of trading day Dec 6

PRODUCTS = {"xrp-1h": "target", "eth-1h": "target", "sol-1h": "control", "btc-1h": "control"}
SMALL_MAX = 10.0          # contracts: "small" taker fills are <= this
FLIP_RATE = 0.23          # tick-rule error rate (5m: right on 77% of fill groups)
TRIM = 0.05               # share of windows trimmed at each end, by window P&L
SIM_REPS = 2000
SEED = 20261207
PRICE_BANDS = ((0.0, 0.1), (0.1, 0.2), (0.2, 0.3), (0.3, 0.4), (0.4, 0.5 + 1e-9))
TIME_EDGES = (0, 15, 60, 300, 900, 1800, 3601)   # seconds left, bands [lo, hi)
TIME_LABELS = ("0-15s", "15-60s", "1-5m", "5-15m", "15-30m", "30-60m")
KEEP = ["gid", "slug", "ts_ns", "seq", "price", "qty", "window_start", "window_end",
        "up_won", "taker_buys_up", "side_source", "raw"]


# ---- helpers -----------------------------------------------------------------------------


def clean(x):
    """JSON-safe copy: numpy scalars to Python, NaN and inf to None."""
    if isinstance(x, dict):
        return {str(k): clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [clean(v) for v in x]
    if isinstance(x, np.generic):
        x = x.item()
    if isinstance(x, float) and not math.isfinite(x):
        return None
    return x


def est(P: np.ndarray, S: np.ndarray) -> dict:
    """Edge in cents per contract over windows (P, S per window), cluster-t interval."""
    th, lo, hi, df = cluster_t_ratio(P, S)
    return {"edge_c": 100 * th, "lo_c": 100 * lo, "hi_c": 100 * hi, "df": df,
            "pnl_usd": float(P.sum()), "contracts": float(S.sum()),
            "windows_with_fills": int((S > 0).sum())}


def fmt(e: dict) -> str:
    if e["contracts"] <= 0:
        return "n/a"
    return (f"{e['edge_c']:+.2f}c [{e['lo_c']:+.2f}, {e['hi_c']:+.2f}] "
            f"({e['contracts']:,.0f} ct, ${e['pnl_usd']:,.0f})")


def markets_in_range(root: Path, product: str) -> pl.DataFrame:
    """Settled records of the windows in range, read from UTC date partitions Nov 22 to
    Dec 6 only (the windows' own start dates)."""
    lo, hi = FIRST_DAY.isoformat(), LAST_DAY.isoformat()
    files = [f for f in sorted((root / "us" / product / "markets").glob("date=*/*.parquet"))
             if lo <= f.parent.name[5:] <= hi]
    raw = pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
    return (raw.unique("slug", keep="last")
            .filter(pl.col("window_start").is_between(WIN_LO, WIN_HI - 1))
            .sort("window_start"))


def check_no_prints_or_books(root: Path, product: str) -> None:
    """Sides are tick-only only if no recorded prints or books fall in the window range
    (directory names only, no file is read)."""
    lo, hi = "2026-11-21", LAST_DAY.isoformat()
    for table in ("trades", "books"):
        base = root / "us" / product / table
        if not base.exists():
            continue
        hit = [d.name for d in sorted(base.glob("date=*")) if lo <= d.name[5:] <= hi]
        if hit:
            raise SystemExit(f"{product}: {table} partitions in range {hit}; this script "
                             "assumes tick-rule sides only, so it needs a change")


def raw_tick(f: pl.DataFrame) -> pl.DataFrame:
    """The tick before carry-forward, as census/us_sides.py computes it: the sign of the
    group's VWAP change against the previous group in the market; null when unchanged."""
    g = (f.group_by("group")
         .agg(slug=pl.first("slug"), t0=pl.first("ts_ns"),
              vwap=(pl.col("price") * pl.col("qty")).sum() / pl.col("qty").sum())
         .sort("slug", "t0")
         .with_columns(_prev=pl.col("vwap").shift(1).over("slug"))
         .with_columns(raw=pl.when(pl.col("vwap") > pl.col("_prev") + 1e-9).then(True)
                       .when(pl.col("vwap") < pl.col("_prev") - 1e-9).then(False)
                       .otherwise(None)))
    return f.join(g.select("group", "raw"), on="group", how="left")


def load_fills(root: Path, product: str, mk: pl.DataFrame) -> tuple[pl.DataFrame, list[str]]:
    """Every Time & Sales fill of the window set, with its inferred side (census code)."""
    load_day = day_loader(root, product)
    frames, days = [], []
    for i, day in enumerate(DAYS):
        tns, prints, books = load_day(day)
        if tns.is_empty():
            continue
        f, _ = us_census.day_inputs(tns, mk, prints, books, ())
        if f.is_empty():
            continue
        f = raw_tick(f).with_columns(gid=pl.col("group") + i * 10**9)
        frames.append(f.select(KEEP))
        days.append(day)
    return pl.concat(frames, how="diagonal_relaxed"), days


def concentration(P: np.ndarray, S: np.ndarray) -> dict:
    G = len(P)
    tot = float(P.sum())
    best = np.argsort(-P, kind="stable")
    worst = np.argsort(P, kind="stable")
    k = math.floor(TRIM * G)
    kept = worst[k:G - k]
    gains = float(P[P > 0].sum())
    out = {"total_pnl_usd": tot, "windows": G,
           "best": {}, "worst": {}, "drop_best": {}}
    for n in (1, 5, 10):
        top = float(P[best[:n]].sum())
        bot = float(P[worst[:n]].sum())
        out["best"][str(n)] = {"pnl_usd": top, "share_of_total": top / tot if tot else None,
                               "share_of_gross_gains": top / gains if gains else None}
        out["worst"][str(n)] = {"pnl_usd": bot, "share_of_total": bot / tot if tot else None}
        out["drop_best"][str(n)] = est(P[best[n:]], S[best[n:]])
    out["trimmed"] = {**est(P[kept], S[kept]), "trim_each_end_windows": k}
    has = S > 0
    out["windows_with_fills"] = int(has.sum())
    out["median_window_pnl_usd"] = float(np.median(P))
    out["median_window_pnl_with_fills_usd"] = float(np.median(P[has])) if has.any() else None
    out["mean_window_pnl_usd"] = float(P.mean())
    out["share_of_windows_positive"] = float((P[has] > 0).mean()) if has.any() else None
    return out


def analyse(root: Path, prod: Product, params: CensusParams, programs: list) -> dict:
    product = prod.name
    check_no_prints_or_books(root, product)
    mk_raw = markets_in_range(root, product)
    mk = us_census.us_markets_frame(mk_raw, programs)
    pm = prepare_markets(mk)
    W = pm["window_start"].to_numpy().astype(np.int64)
    G = len(W)
    dayw = np.array([trading_day_of(int(w)) for w in W])
    fl, days = load_fills(root, product, mk)

    mism = fl.filter((pl.col("side_source") == "tick") & pl.col("raw").is_not_null()
                     & pl.col("taker_buys_up").is_not_null()
                     & (pl.col("taker_buys_up") != pl.col("raw"))).height
    un = fl.filter(pl.col("taker_buys_up").is_null())
    s = (fl.filter(pl.col("taker_buys_up").is_not_null())
         .with_columns(
             p=pl.col("price"),
             up=pl.col("up_won").cast(pl.Float64),
             tb=pl.col("taker_buys_up"),
             carried=(pl.col("side_source") == "tick") & pl.col("raw").is_null(),
             tick_clear=(pl.col("side_source") == "tick") & pl.col("raw").is_not_null(),
             p_up=pl.col("price"),
             sec=pl.col("ts_ns") // 10**9 - pl.col("window_start"),
             tl=pl.col("window_end") - pl.col("ts_ns") // 10**9,
         ).with_columns(
             tgt=target_filter(prod, params),
             pnl=pl.when(pl.col("tb")).then(pl.col("qty") * (pl.col("p") - pl.col("up")))
             .otherwise(pl.col("qty") * (pl.col("up") - pl.col("p"))),
             xabs=pl.col("qty") * (pl.col("up") - pl.col("p")).abs(),
             cpx=pl.when(pl.col("tb")).then(pl.col("p")).otherwise(1 - pl.col("p")),
             mny=(pl.col("p") - 0.5).abs(),
         ))
    widx = np.searchsorted(W, s["window_start"].to_numpy())
    if not np.array_equal(W[widx], s["window_start"].to_numpy()):
        raise SystemExit(f"{product}: fill windows missing from the market set")
    A = {
        "widx": widx,
        "gidx": np.unique(s["gid"].to_numpy(), return_inverse=True)[1].astype(np.int64),
        "qty": s["qty"].to_numpy(), "pnl": s["pnl"].to_numpy(),
        "xabs": s["xabs"].to_numpy(), "cpx": s["cpx"].to_numpy(), "mny": s["mny"].to_numpy(),
        "tl": s["tl"].to_numpy(), "sec": s["sec"].to_numpy(), "tgt": s["tgt"].to_numpy(),
        "carried": s["carried"].to_numpy(), "tick_clear": s["tick_clear"].to_numpy(),
    }
    A["pnl_b1"] = np.where(A["carried"], -A["xabs"], A["pnl"])   # adverse, every carried fill
    A["pnl_b2"] = np.where(A["carried"], -A["pnl"], A["pnl"])    # carried sign reversed
    n = s.height
    qty, pnl, tgt = A["qty"], A["pnl"], A["tgt"]
    ALL = np.ones(n, dtype=bool)
    T = tgt
    cheap = A["cpx"] < 0.5

    def agg(m, value=None):
        v = pnl if value is None else value
        w = widx[m]
        return (np.bincount(w, weights=v[m], minlength=G),
                np.bincount(w, weights=qty[m], minlength=G))

    def E(m, value=None) -> dict:
        return est(*agg(m, value))

    P_all, _ = agg(ALL)
    P_T, _ = agg(T)
    P_all_tot, P_T_tot = float(P_all.sum()), float(P_T.sum())

    # A. reproduction of the census (official code path) and the saved JSON
    rep = us_census.run(day_loader(root, product), mk_raw, prod, params, programs,
                        WIN_LO, WIN_HI, horizons=(), drop_sources=())
    reg = rep.result.regimes
    jpath = ROOT / "reports" / f"census_{product}_nov22_dec6.json"
    jdata = json.loads(jpath.read_text())["regimes"][0] if jpath.exists() else None
    cr = reg[0]
    repro = {
        "regimes": len(reg),
        "ours": {"overall": E(ALL), "target": E(T)},
        "census_run": {
            "overall_shares": cr.overall.shares, "overall_pnl_usd": cr.overall.pnl,
            "overall_edge_c": cr.overall.edge_c,
            "target_shares": cr.e2.stat.shares, "target_pnl_usd": cr.e2.stat.pnl,
            "target_edge_c": cr.e2.stat.edge_c},
    }
    repro["ours_matches_census_run"] = bool(
        abs(cr.overall.shares - float(qty.sum())) < 1e-6
        and abs(cr.overall.pnl - P_all_tot) < 1e-6
        and abs(cr.e2.stat.pnl - P_T_tot) < 1e-6)
    if jdata is not None:
        repro["saved_json"] = {
            "overall_shares": jdata["overall"]["shares"],
            "overall_pnl_usd": jdata["overall"]["pnl"],
            "target_shares": jdata["e2"]["stat"]["shares"],
            "target_pnl_usd": jdata["e2"]["stat"]["pnl"],
            "target_edge_c": jdata["e2"]["stat"]["edge_c"]}
        repro["ours_matches_saved_json"] = bool(
            abs(jdata["overall"]["pnl"] - P_all_tot) < 1e-3
            and abs(jdata["e2"]["stat"]["pnl"] - P_T_tot) < 1e-3)

    # B. sides and sample
    side = {
        "sided_fills": s.height, "sided_contracts": float(qty.sum()),
        "unsided_fills": un.height, "unsided_contracts": float(un["qty"].sum()),
        "stream_or_quote_fills": int(fl.filter(pl.col("side_source") != "tick").height),
        "tick_mismatch_vs_raw": int(mism),
        "carried_contract_share_all": float(qty[A["carried"]].sum() / qty.sum()),
        "carried_contract_share_target": float(qty[T & A["carried"]].sum() / qty[T].sum()),
        "tick_clear_contract_share_all": float(qty[A["tick_clear"]].sum() / qty.sum()),
        "fills_outside_window": int(((A["sec"] < 0) | (A["sec"] >= prod.tenor_s)).sum()),
        "days_with_fills": len(days), "windows_with_fills": int((agg(ALL)[1] > 0).sum()),
        "target_fills": int(T.sum()),
    }

    # C. concentration by window and the day-level leave-one-out
    conc = {"target": concentration(P_T, agg(T)[1]), "all": concentration(P_all, agg(ALL)[1])}
    lodo = {}
    for name, mask in (("target", T), ("all", ALL)):
        P, S = agg(mask)
        rows = []
        for d in sorted(set(dayw.tolist())):
            drop = dayw == d
            e = est(P[~drop], S[~drop])
            dP, dS = float(P[drop].sum()), float(S[drop].sum())
            rows.append({"day": d, "windows": int(drop.sum()), "day_pnl_usd": dP,
                         "day_edge_c": 100 * dP / dS if dS > 0 else None,
                         "edge_without_day_c": e["edge_c"], "lo_c": e["lo_c"],
                         "hi_c": e["hi_c"]})
        ex = [r["edge_without_day_c"] for r in rows]
        lo_i, hi_i = int(np.nanargmin(ex)), int(np.nanargmax(ex))
        lodo[name] = {
            "rows": rows,
            "min_edge_without_day_c": ex[lo_i], "min_dropped_day": rows[lo_i]["day"],
            "max_edge_without_day_c": ex[hi_i], "max_dropped_day": rows[hi_i]["day"],
            "positive_days": int(sum(1 for r in rows if r["day_pnl_usd"] > 0)),
            "days": len(rows)}

    # D. where the edge comes from: |p - 0.5| bands and time left (all sided fills and
    # the E2 target), with the taker's cheap (<0.5) and dear contract split
    price_bands = []
    for lo, hi in PRICE_BANDS:
        m = (A["mny"] >= lo) & (A["mny"] < hi)
        price_bands.append({
            "band": f"{lo:.2f}-{min(hi, 0.5):.2f}", "fills": int(m.sum()),
            "share_of_pnl_all": float(agg(m & ALL)[0].sum() / P_all_tot),
            "share_of_contracts_all": float(qty[m].sum() / qty.sum()),
            "all": E(m), "all_taker_buys_cheap": E(m & cheap),
            "all_taker_buys_dear": E(m & ~cheap),
            "target": E(m & T), "target_taker_buys_cheap": E(m & T & cheap),
            "target_taker_buys_dear": E(m & T & ~cheap)})
    cheap_dear = {"all_taker_buys_cheap": E(cheap), "all_taker_buys_dear": E(~cheap),
                  "target_taker_buys_cheap": E(T & cheap),
                  "target_taker_buys_dear": E(T & ~cheap)}
    time_left = []
    for lo, hi, lab in zip(TIME_EDGES[:-1], TIME_EDGES[1:], TIME_LABELS, strict=True):
        m = (A["tl"] >= lo) & (A["tl"] < hi)
        time_left.append({
            "left": lab, "fills": int(m.sum()),
            "share_of_pnl_all": float(agg(m & ALL)[0].sum() / P_all_tot),
            "share_of_contracts_all": float(qty[m].sum() / qty.sum()),
            "all": E(m), "target": E(m & T)})

    # E. trade size and whether a few large fills drive the edge (target fills)
    small = qty <= SMALL_MAX
    size = {
        "small_all": E(small), "large_all": E(~small),
        "small_target": E(small & T), "large_target": E(~small & T),
        "large_share_of_contracts_target": float(qty[~small & T].sum() / qty[T].sum()),
        "large_share_of_pnl_target": float(agg(~small & T)[0].sum() / P_T_tot),
        "max_fill_contracts_target": float(qty[T].max()),
    }
    ti = np.flatnonzero(T)
    by_qty = ti[np.argsort(-qty[ti], kind="stable")]
    by_pnl = ti[np.argsort(-pnl[ti], kind="stable")]

    def without(idx) -> np.ndarray:
        m = T.copy()
        m[idx] = False
        return m

    k1 = math.ceil(0.01 * len(ti))
    drivers = {
        "largest_fill": {"contracts": float(qty[by_qty[0]]), "pnl_usd": float(pnl[by_qty[0]]),
                         "share_of_target_pnl": float(pnl[by_qty[0]] / P_T_tot)},
        "top10_pnl_share_of_target": float(pnl[by_pnl[:10]].sum() / P_T_tot),
        "drop_top1pct_by_size": {"fills_dropped": k1, **E(without(by_qty[:k1]))},
        "drop_top10_by_size": E(without(by_qty[:10])),
        "drop_top10_by_pnl": E(without(by_pnl[:10])),
    }

    # F. side-inference sensitivity
    factor = 1 - 2 * FLIP_RATE
    obs = E(T)
    rng = np.random.default_rng(SEED)
    pt, gt = pnl[T], A["gidx"][T]
    n_g = int(A["gidx"].max()) + 1
    ratios = np.empty(SIM_REPS)
    for r in range(SIM_REPS):
        flip = rng.random(n_g) < FLIP_RATE
        sgn = 1.0 - 2.0 * flip[gt]
        ratios[r] = float((sgn * pt).sum() / pt.sum())
    attenuation = {
        "flip_rate": FLIP_RATE, "factor_1_minus_2e": factor,
        "observed_target": obs,
        "implied_true_target_if_errors_random": {
            "edge_c": obs["edge_c"] / factor, "lo_c": obs["lo_c"] / factor,
            "hi_c": obs["hi_c"] / factor},
        "simulated_ratio_mean": float(ratios.mean()),
        "simulated_ratio_median": float(np.median(ratios)),
        "simulated_ratio_2_5": float(np.percentile(ratios, 2.5)),
        "simulated_ratio_97_5": float(np.percentile(ratios, 97.5)),
    }
    carT = T & A["carried"]
    D_T = float((A["xabs"] + pnl)[carT].sum())
    worst = {
        "carried_fills_target": int(carT.sum()),
        "b1_adverse_every_carried_fill_target": E(T, A["pnl_b1"]),
        "b1_adverse_every_carried_fill_all": E(ALL, A["pnl_b1"]),
        "b2_carried_sign_reversed_target": E(T, A["pnl_b2"]),
        "b2_carried_sign_reversed_all": E(ALL, A["pnl_b2"]),
        "adverse_share_to_erase_target_edge": (P_T_tot / D_T) if D_T > 0 else None,
    }
    tickclear = {"target": E(T & A["tick_clear"]), "all": E(ALL & A["tick_clear"]),
                 "target_contract_share": float(qty[T & A["tick_clear"]].sum() / qty[T].sum()),
                 "all_contract_share": float(qty[A["tick_clear"]].sum() / qty.sum())}
    sides = {"attenuation": attenuation, "worst_case": worst, "tick_clear_only": tickclear}

    return {
        "windows": G, "markets_regimes": int(pm["regime"].n_unique()), "side_sources": side,
        "reproduction": repro,
        "headline": {"all": E(ALL), "target": E(T)},
        "concentration": conc, "leave_one_day_out": lodo,
        "price_bands": price_bands, "cheap_vs_dear": cheap_dear, "time_left": time_left,
        "size": size, "large_fill_drivers": drivers, "side_sensitivity": sides,
    }


def print_summary(product: str, role: str, r: dict) -> None:
    sd, rp = r["side_sources"], r["reproduction"]
    print(f"\n=== {product} ({role}) windows {r['windows']}, days {sd['days_with_fills']}, "
          f"regimes {r['markets_regimes']} ===")
    print(f"sides: tick-only {sd['sided_fills']:,} fills; unsided "
          f"{sd['unsided_contracts']:,.0f} ct; carried (zero tick) "
          f"{sd['carried_contract_share_all']:.1%} of contracts, "
          f"{sd['carried_contract_share_target']:.1%} in target; "
          f"mismatches {sd['tick_mismatch_vs_raw']}")
    print(f"reproduction: matches census run {rp['ours_matches_census_run']}, "
          f"saved JSON {rp.get('ours_matches_saved_json')}; "
          f"census target {rp['census_run']['target_edge_c']:+.3f}c")
    print(f"  all  {fmt(r['headline']['all'])}")
    print(f"  E2   {fmt(r['headline']['target'])}")
    c = r["concentration"]["target"]
    print(f"1. target top1/5/10 windows share of total "
          f"{c['best']['1']['share_of_total']:.2f} / {c['best']['5']['share_of_total']:.2f} / "
          f"{c['best']['10']['share_of_total']:.2f}, of gross gains "
          f"{c['best']['1']['share_of_gross_gains']:.2f} / "
          f"{c['best']['5']['share_of_gross_gains']:.2f} / "
          f"{c['best']['10']['share_of_gross_gains']:.2f}; drop best 10: "
          f"{fmt(c['drop_best']['10'])}; "
          f"trimmed 5%+5%: {fmt(c['trimmed'])}; windows with fills "
          f"{c['windows_with_fills']}, median window (with fills) "
          f"${c['median_window_pnl_with_fills_usd']:.2f}, positive "
          f"{c['share_of_windows_positive']:.1%}")
    ld = r["leave_one_day_out"]["target"]
    print(f"2. LODO target: min {ld['min_edge_without_day_c']:+.2f}c "
          f"(drop {ld['min_dropped_day']}), max {ld['max_edge_without_day_c']:+.2f}c "
          f"(drop {ld['max_dropped_day']}); positive days "
          f"{ld['positive_days']}/{ld['days']}")
    for b in r["price_bands"]:
        print(f"3. |p-.5| {b['band']}: all {fmt(b['all'])} share "
              f"{b['share_of_pnl_all']:+.2f}; cheap {b['all_taker_buys_cheap']['edge_c']:+.2f} "
              f"dear {b['all_taker_buys_dear']['edge_c']:+.2f}")
    for t in r["time_left"]:
        print(f"3. left {t['left']}: all {fmt(t['all'])} share {t['share_of_pnl_all']:+.2f}")
    z = r["size"]
    print(f"4. small<=10 target {fmt(z['small_target'])}; large target "
          f"{fmt(z['large_target'])}; large share ct "
          f"{z['large_share_of_contracts_target']:.1%} pnl "
          f"{z['large_share_of_pnl_target']:+.2f}")
    dv = r["large_fill_drivers"]
    print(f"4. drop top1% by size {fmt(dv['drop_top1pct_by_size'])}; drop top10 by pnl "
          f"{fmt(dv['drop_top10_by_pnl'])}; top10 pnl share "
          f"{dv['top10_pnl_share_of_target']:.2f}")
    sv = r["side_sensitivity"]
    at = sv["attenuation"]
    print(f"5a. attenuation {at['factor_1_minus_2e']:.2f} (MC median "
          f"{at['simulated_ratio_median']:.3f} [{at['simulated_ratio_2_5']:.2f}, "
          f"{at['simulated_ratio_97_5']:.2f}]); implied true if random "
          f"{at['implied_true_target_if_errors_random']['edge_c']:+.2f}c")
    wc = sv["worst_case"]
    print(f"5b. b1 adverse target {fmt(wc['b1_adverse_every_carried_fill_target'])}; "
          f"b2 reversed {fmt(wc['b2_carried_sign_reversed_target'])}; adverse share to erase "
          f"{wc['adverse_share_to_erase_target_edge']}")
    tc = sv["tick_clear_only"]
    print(f"5c. tick-clear only target {fmt(tc['target'])} "
          f"({tc['target_contract_share']:.1%} of ct)")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Stress test of the 1h maker census.")
    ap.add_argument("--json", default=str(ROOT / "reports" / "stress_1h_census.json"))
    a = ap.parse_args(argv)
    rcfg = loader.load("research")
    cfg = loader.load("live_us")
    params = CensusParams.from_config(rcfg)
    programs = us_census.fee_programs(cfg)
    root = ROOT / cfg["record"]["data_root"]
    out: dict = {
        "window_set": {"first_window": WIN_LO, "end_exclusive": WIN_HI,
                       "trading_days": DAYS},
        "method": {
            "maker_pnl": "gross to resolution, cents per contract (census/us_census.py)",
            "target": "E2 target: p in (0.2, 0.8), more than 15 s left",
            "intervals": "window-clustered cluster-t, G - 1 df, G = all windows in the set",
            "sides": "tick rule only (no 1h prints or books before Dec 7)",
            "carried": "zero tick: group VWAP equal to the previous group's; tick carried forward",
        },
        "products": {},
    }
    for product, role in PRODUCTS.items():
        prod = loader.product(rcfg, product)
        res = analyse(root, prod, params, programs)
        out["products"][product] = {"role": role, **res}
        print_summary(product, role, res)
    path = Path(a.json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(clean(out), indent=2))
    print(f"\nJSON written to {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
