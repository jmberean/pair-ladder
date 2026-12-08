# ruff: noqa: E501
"""Does the UTC hour (or weekday vs weekend) change what a maker earns on Polymarket US
crypto Up/Down markets, strongly enough to schedule quoting around?

Run from the repo root: uv run python scripts/time_of_day_edge.py
Read-only: settled windows from data/us/<product>/markets, Time & Sales from
data/us/<product>/tns, prints and books via the census code (census/us_census.py and
census/us_sides.py, the same path as `pl us-census`). Writes reports/time_of_day_edge.json
and prints a summary. Nothing is cached under data/.

Definitions (the E2 census, unchanged):
  edge   maker P&L to settlement per contract, cents, gross (maker fees are zero on the
         takerOnly schedule). Band: p between 0.2 and 0.8 and more than 15 s left
         (census.maker_census.target_filter).
  sides  stream where printed, else quote rule (books, from ~Dec 6), else tick rule.
         The `tick_dropped` results remove tick-rule sides (census --sides exact).

Unit and clustering:
  The window is the unit. Every window sits inside one UTC hour (checked: a fill whose UTC
  hour differs from its window's is counted in `hour_mismatch`), so a window's P&L and
  contracts go to its start hour. Windows with no fills count as zero. Intervals are
  window-clustered cluster-t (census/stats.cluster_t_ratio); a day-clustered bootstrap
  (resampling trading days) is the check.

Tests:
  Joint, per product: T = sum over hours of R_h^2 / V_h with r_w = P_w - e S_w (e the
  product's overall edge), R_h and V_h the sums of r and r^2 over the windows in hour h.
  p-value: hour labels permuted among the windows of the same trading day (primary: keeps
  day-level shocks); pooled permutation across all windows is a check.
  Hour and 4-hour block tests: two-sided cluster-t on edge = 0. Benjamini-Hochberg over
  all testable hour tests, all block tests and all joint tests (separate families).

Stability: week 1 is trading days 11-22 to 11-29, week 2 is 11-30 to 12-07. Each week has its
own joint test and its own hour and block edges. Products with fewer than MIN_DAYS trading
days are reported but not tested.

Check: btc-5m 6-hour blocks on the census's own window range must reproduce the numbers in
reports/us_census_btc5m_20261122_20261205.json (same sides, same band).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl
from scipy import stats as sp_stats

from census.maker_census import CensusParams, target_filter
from census.stats import cluster_t_ratio
from census.us_census import day_inputs, fee_programs, us_markets_frame
from census.us_data import day_loader
from config import loader
from recorder.tns import trading_day_of
from recorder.us_settle import load_markets

ROOT = Path(__file__).resolve().parents[1]
PRODUCTS = ["btc-5m", "btc-15m", "eth-5m", "xrp-5m", "sol-5m",
            "eth-1h", "xrp-1h", "sol-1h", "btc-1h"]
WEEK1_LAST_DAY = "2026-11-29"        # trading days up to here are week 1
MIN_DAYS = 5                         # fewer trading days: reported, not tested
BLOCK_H = 4
N_HOURS = 24
CENTS = 100.0
BASELINE = ROOT / "reports" / "us_census_btc5m_20261122_20261205.json"
BASE_PRODUCT = "btc-5m"


def _f(x) -> float | None:
    """Plain float for JSON, None for NaN and inf."""
    if x is None:
        return None
    x = float(x)
    return x if math.isfinite(x) else None


# ---- fills to window sums ----------------------------------------------------------------

def _maker_pnl(side: pl.Expr) -> pl.Expr:
    """Maker P&L in dollars for fills whose taker-buys-Up side is known (null otherwise)."""
    up = pl.col("up_won").cast(pl.Float64)
    px, q = pl.col("price"), pl.col("qty")
    return pl.when(side.is_not_null()).then(
        pl.when(side).then(q * (px - up)).otherwise(q * (up - px)))


def aggregate_day(f: pl.DataFrame, prod, params: CensusParams) -> pl.DataFrame:
    """One row per window of one trading day: band sums with all sides (P, S) and with
    tick-rule sides dropped (Px, Sx), volumes, side sources and alignment checks."""
    f = f.with_columns(sec=pl.col("ts_ns") // 1_000_000_000 - pl.col("window_start"),
                       p_up=pl.col("price"))
    f = f.with_columns(
        band=target_filter(prod, params),
        out_of_window=(pl.col("sec") < 0) | (pl.col("sec") >= prod.tenor_s),
        side_x=pl.when(pl.col("side_source") != "tick").then(pl.col("taker_buys_up"))
        .otherwise(pl.lit(None, dtype=pl.Boolean)),
        notional=pl.col("qty") * pl.col("price"),
        hour_mismatch=((pl.col("ts_ns") // 1_000_000_000) % 86400 // 3600)
        != ((pl.col("window_start") % 86400) // 3600),
    )
    f = f.with_columns(pnl=_maker_pnl(pl.col("taker_buys_up")),
                       pnl_x=_maker_pnl(pl.col("side_x")))
    b = pl.col("band")
    sided = pl.col("taker_buys_up").is_not_null()
    src = pl.col("side_source")
    return f.group_by("window_start").agg(
        P=pl.col("pnl").filter(b & sided).sum(),
        S=pl.col("qty").filter(b & sided).sum(),
        Px=pl.col("pnl_x").filter(b).sum(),
        Sx=pl.col("qty").filter(b & pl.col("side_x").is_not_null()).sum(),
        Q_band=pl.col("qty").filter(b).sum(),
        N_band=pl.col("notional").filter(b).sum(),
        Q_stream=pl.col("qty").filter(b & (src == "stream")).sum(),
        Q_quote=pl.col("qty").filter(b & (src == "quote")).sum(),
        Q_tick=pl.col("qty").filter(b & (src == "tick")).sum(),
        Q_unsided=pl.col("qty").filter(b & ~sided).sum(),
        Q_all=pl.col("qty").sum(),
        N_all=pl.col("notional").sum(),
        P_all=pl.col("pnl").filter(sided).sum(),
        S_all=pl.col("qty").filter(sided).sum(),
        n_fills=pl.len(),
        hour_mismatch=pl.col("hour_mismatch").sum(),
        out_of_window=pl.col("out_of_window").sum(),
    )


def product_windows(root: Path, product: str, rcfg: dict, cfg: dict
                    ) -> tuple[pl.DataFrame, dict]:
    """Every settled window whose trading day has Time & Sales, with its band sums."""
    prod = loader.product(rcfg, product)
    params = CensusParams.from_config(rcfg)
    mk = us_markets_frame(load_markets(root, product), fee_programs(cfg))
    mk = mk.filter(pl.col("up_won").is_not_null())
    mk = mk.with_columns(td=pl.Series([trading_day_of(int(w)) for w in
                                       mk["window_start"].to_list()], dtype=pl.String))
    tns_dir = root / "us" / product / "tns"
    avail = {d.name[5:] for d in tns_dir.glob("date=*") if any(d.glob("*.parquet"))}
    all_days = set(mk["td"].to_list())
    days = sorted(all_days & avail)
    load_day = day_loader(root, product)
    parts = []
    for day in days:
        tns, prints, books = load_day(day)
        if tns.is_empty():
            continue
        f, _ = day_inputs(tns, mk, prints, books, ())
        if f.is_empty():
            continue
        parts.append(aggregate_day(f, prod, params))
    if not parts:
        raise SystemExit(f"{product}: no settled windows with Time & Sales")
    agg = pl.concat(parts)
    win = (mk.filter(pl.col("td").is_in(days)).select("window_start", "td")
           .join(agg, on="window_start", how="left"))
    num = [c for c in agg.columns if c != "window_start"]
    win = win.with_columns([pl.col(c).fill_null(0) for c in num])
    diag = {
        "days": days,
        "windows": win.height,
        "windows_no_tns_day": int(mk.filter(~pl.col("td").is_in(avail)).height),
        "fills": int(win["n_fills"].sum()),
        "fill_hour_mismatch": int(win["hour_mismatch"].sum()),
        "fills_out_of_window": int(win["out_of_window"].sum()),
        "windows_no_fills": int((win["n_fills"] == 0).sum()),
    }
    return win.sort("window_start"), diag


# ---- statistics --------------------------------------------------------------------------

def t_cell(P: np.ndarray, S: np.ndarray) -> dict:
    """Window-clustered cluster-t edge (cents per contract) with its two-sided p for 0."""
    nan = float("nan")
    theta, lo, hi, df = cluster_t_ratio(P, S)
    if not all(math.isfinite(v) for v in (theta, lo, hi)) or df < 1:
        return {"edge_c": nan, "lo_c": nan, "hi_c": nan, "p": nan}
    se = (hi - lo) / (2 * sp_stats.t.ppf(0.975, df))
    p = 2 * sp_stats.t.sf(abs(theta / se), df) if se > 0 else nan
    return {"edge_c": CENTS * theta, "lo_c": CENTS * lo, "hi_c": CENTS * hi, "p": float(p)}


def day_boot(P: np.ndarray, S: np.ndarray, day: np.ndarray, reps: int,
             rng: np.random.Generator) -> tuple[float, float]:
    """Day-clustered bootstrap 95% interval (cents) for the ratio sum(P)/sum(S)."""
    if len(P) == 0 or S.sum() <= 0:
        return float("nan"), float("nan")
    codes, inv = np.unique(day, return_inverse=True)
    if len(codes) < 2:
        return float("nan"), float("nan")
    Pd = np.bincount(inv, weights=P, minlength=len(codes))
    Sd = np.bincount(inv, weights=S, minlength=len(codes))
    idx = rng.integers(0, len(codes), size=(reps, len(codes)))
    bS = Sd[idx].sum(axis=1)
    ok = bS > 0
    r = Pd[idx].sum(axis=1)[ok] / bS[ok]
    lo, hi = np.percentile(r, [2.5, 97.5])
    return CENTS * float(lo), CENTS * float(hi)


def joint_stat(r: np.ndarray, lab: np.ndarray) -> float:
    R = np.bincount(lab, weights=r, minlength=N_HOURS)
    V = np.bincount(lab, weights=r * r, minlength=N_HOURS)
    ok = V > 0
    return float(np.sum(R[ok] ** 2 / V[ok]))


def perm_p(r: np.ndarray, lab: np.ndarray, groups: list[np.ndarray], t_obs: float,
           perms: int, rng: np.random.Generator) -> float:
    hits = 0
    for _ in range(perms):
        lp = lab.copy()
        for g in groups:
            lp[g] = lab[g][rng.permutation(len(g))]
        if joint_stat(r, lp) >= t_obs * (1 - 1e-12):
            hits += 1
    return (hits + 1) / (perms + 1)


def joint_test(P: np.ndarray, S: np.ndarray, hour: np.ndarray, day: np.ndarray,
               perms: int, rng: np.random.Generator) -> dict:
    nan = float("nan")
    if len(P) < 2 or S.sum() <= 0:
        return {"T": nan, "p_strat": nan, "p_pooled": nan, "edge_c": nan}
    e = P.sum() / S.sum()
    r = P - e * S
    t_obs = joint_stat(r, hour)
    groups = [np.where(day == d)[0] for d in np.unique(day)]
    return {
        "T": t_obs,
        "p_strat": perm_p(r, hour, groups, t_obs, perms, rng),
        "p_pooled": perm_p(r, hour, [np.arange(len(P))], t_obs, perms, rng),
        "edge_c": CENTS * e,
    }


def weekend_diff(P: np.ndarray, S: np.ndarray, we: np.ndarray, day: np.ndarray,
                 reps: int, rng: np.random.Generator) -> dict:
    nan = float("nan")
    i_we, i_wd = np.where(we)[0], np.where(~we)[0]
    if len(i_we) < 2 or len(i_wd) < 2:
        return {"weekend_c": nan, "weekday_c": nan, "diff_c": nan}

    def ratio(i: np.ndarray) -> float:
        return P[i].sum() / S[i].sum() if S[i].sum() > 0 else nan

    e_we, e_wd = ratio(i_we), ratio(i_wd)
    s_we = rng.integers(0, len(i_we), size=(reps, len(i_we)))
    s_wd = rng.integers(0, len(i_wd), size=(reps, len(i_wd)))
    with np.errstate(divide="ignore", invalid="ignore"):
        db = P[i_we][s_we].sum(1) / S[i_we][s_we].sum(1) - \
            P[i_wd][s_wd].sum(1) / S[i_wd][s_wd].sum(1)
    db = db[np.isfinite(db)]
    # day-clustered: resample trading days, each day carrying its weekend and weekday windows
    codes, inv = np.unique(day, return_inverse=True)
    D = len(codes)

    def by_day(x: np.ndarray, m: np.ndarray) -> np.ndarray:
        return np.bincount(inv, weights=np.where(m, x, 0.0), minlength=D)

    Pw, Sw, Pn, Sn = by_day(P, we), by_day(S, we), by_day(P, ~we), by_day(S, ~we)
    idx = rng.integers(0, D, size=(reps, D))
    with np.errstate(divide="ignore", invalid="ignore"):
        dd = Pw[idx].sum(1) / Sw[idx].sum(1) - Pn[idx].sum(1) / Sn[idx].sum(1)
    dd = dd[np.isfinite(dd)]
    wlo, whi = np.percentile(db, [2.5, 97.5])
    dlo, dhi = np.percentile(dd, [2.5, 97.5]) if dd.size else (nan, nan)
    return {
        "weekend_windows": int(len(i_we)), "weekday_windows": int(len(i_wd)),
        "weekend_c": CENTS * e_we, "weekday_c": CENTS * e_wd,
        "diff_c": CENTS * (e_we - e_wd),
        "diff_window_lo_c": CENTS * float(wlo), "diff_window_hi_c": CENTS * float(whi),
        "diff_day_lo_c": CENTS * float(dlo), "diff_day_hi_c": CENTS * float(dhi),
    }


def bh(ps: list[float | None]) -> list[float | None]:
    """Benjamini-Hochberg q-values; None where the p-value is missing."""
    arr = np.array([np.nan if p is None else p for p in ps], dtype=float)
    out = np.full(len(arr), np.nan)
    idx = np.where(np.isfinite(arr))[0]
    if idx.size:
        order = np.argsort(arr[idx])
        ranked = arr[idx][order]
        m = len(ranked)
        q = np.minimum.accumulate((ranked * m / np.arange(1, m + 1))[::-1])[::-1]
        out[idx[order]] = np.minimum(q, 1.0)
    return [None if not math.isfinite(v) else float(v) for v in out]


# ---- per product -------------------------------------------------------------------------

def analyse(product: str, win: pl.DataFrame, diag: dict, perms: int, reps: int,
            seed: int) -> dict:
    rng = np.random.default_rng(seed)
    P = win["P"].to_numpy().astype(float)
    S = win["S"].to_numpy().astype(float)
    Px = win["Px"].to_numpy().astype(float)
    Sx = win["Sx"].to_numpy().astype(float)
    Qb = win["Q_band"].to_numpy().astype(float)
    Nb = win["N_band"].to_numpy().astype(float)
    Qa = win["Q_all"].to_numpy().astype(float)
    ws = win["window_start"].to_numpy().astype(np.int64)
    hour = ((ws // 3600) % 24).astype(int)
    weekend = np.array([datetime.fromtimestamp(int(s), UTC).weekday() >= 5 for s in ws])
    tds = win["td"].to_list()
    week = np.array([1 if td <= WEEK1_LAST_DAY else 2 for td in tds])
    _, day = np.unique(np.array(tds), return_inverse=True)
    n_days = len(diag["days"])
    tested = n_days >= MIN_DAYS
    n_days_div = max(n_days, 1)
    qsum = {k: float(win[k].sum()) for k in ("Q_stream", "Q_quote", "Q_tick", "Q_unsided")}
    qtot = sum(qsum.values()) or 1.0

    def row(mask: np.ndarray, label, extra=None) -> dict:
        d = dict(label=label, windows=int(mask.sum()), contracts=float(S[mask].sum()),
                 **t_cell(P[mask], S[mask]))
        d["day_lo_c"], d["day_hi_c"] = day_boot(P[mask], S[mask], day[mask], reps, rng)
        d["band_contracts_per_day"] = float(Qb[mask].sum()) / n_days_div
        d["band_usd_per_day"] = float(Nb[mask].sum()) / n_days_div
        d["all_contracts_per_day"] = float(Qa[mask].sum()) / n_days_div
        d["tick_share"] = float(win["Q_tick"].to_numpy()[mask].sum() / S[mask].sum()) \
            if S[mask].sum() > 0 else None
        return d | (extra or {})

    hours = []
    for h in range(N_HOURS):
        m = hour == h
        hours.append(row(m, f"{h:02d}", {"hour": h}))
    blocks = []
    for k in range(N_HOURS // BLOCK_H):
        lo_h = k * BLOCK_H
        m = (hour >= lo_h) & (hour < lo_h + BLOCK_H)
        blocks.append(row(m, f"{lo_h:02d}-{lo_h + BLOCK_H:02d}", {"block": f"{lo_h:02d}-{lo_h + BLOCK_H:02d}"}))

    joint = joint_test(P, S, hour, day, perms, rng)
    per_week: dict[int, dict] = {}
    week_hour_edge: dict[int, list[float]] = {}
    nan = float("nan")
    for w in (1, 2):
        mw = week == w
        if mw.sum() == 0:
            per_week[w] = {"T": nan, "p_strat": nan, "p_pooled": nan, "edge_c": nan}
            week_hour_edge[w] = [nan] * N_HOURS
            for hr in hours:
                hr[f"edge_w{w}"] = nan
            for bl in blocks:
                bl[f"edge_w{w}"] = nan
            continue
        _, dw = np.unique(np.array(tds)[mw], return_inverse=True)
        per_week[w] = joint_test(P[mw], S[mw], hour[mw], dw, perms, rng)
        week_hour_edge[w] = [t_cell(P[mw & (hour == h)], S[mw & (hour == h)])["edge_c"]
                             for h in range(N_HOURS)]
        for hr in hours:
            hr[f"edge_w{w}"] = week_hour_edge[w][hr["hour"]]
        for bl in blocks:
            k = int(bl["block"][:2]) // BLOCK_H
            mb = mw & (hour >= k * BLOCK_H) & (hour < (k + 1) * BLOCK_H)
            bl[f"edge_w{w}"] = t_cell(P[mb], S[mb])["edge_c"]

    # tick-rule sides dropped (census --sides exact)
    blocks_x = []
    for k in range(N_HOURS // BLOCK_H):
        m = (hour >= k * BLOCK_H) & (hour < (k + 1) * BLOCK_H)
        c = t_cell(Px[m], Sx[m])
        blocks_x.append({"block": f"{k * BLOCK_H:02d}-{(k + 1) * BLOCK_H:02d}", "contracts": float(Sx[m].sum()),
                         **c})
    joint_x = joint_test(Px, Sx, hour, day, perms, rng)

    # weekday vs weekend (UTC weekday of the window start)
    wk = weekend_diff(P, S, weekend, day, reps, rng)

    # stability: hour-edge agreement between weeks and block signs
    e1, e2 = np.array(week_hour_edge[1]), np.array(week_hour_edge[2])
    ok = np.isfinite(e1) & np.isfinite(e2)
    rho, rho_p = (float("nan"), float("nan"))
    if ok.sum() >= 3:
        from scipy.stats import spearmanr
        rho, rho_p = spearmanr(e1[ok], e2[ok])
    sign_agree = sum(
        1 for b in blocks
        if np.isfinite(b.get("edge_w1", np.nan)) and np.isfinite(b.get("edge_w2", np.nan))
        and np.sign(b["edge_w1"]) == np.sign(b["edge_w2"]))
    top = max(blocks, key=lambda b: b["edge_c"] if math.isfinite(b["edge_c"]) else -1e9)
    bot = min(blocks, key=lambda b: b["edge_c"] if math.isfinite(b["edge_c"]) else 1e9)

    side_by_week = {}
    for w in (1, 2):
        mw = week == w
        q = {k: float(win[k].to_numpy()[mw].sum()) for k in ("Q_stream", "Q_quote", "Q_tick",
                                                            "Q_unsided")}
        tot = sum(q.values()) or 1.0
        side_by_week[f"week{w}"] = {k.replace("Q_", ""): v / tot for k, v in q.items()}

    out = {
        "product": product, "tested": tested,
        "status": "tested" if tested else f"not tested: {n_days} trading days (< {MIN_DAYS})",
        "trading_days": n_days, "first_day": diag["days"][0] if n_days else None,
        "last_day": diag["days"][-1] if n_days else None,
        "windows": diag["windows"], "windows_no_fills": diag["windows_no_fills"],
        "windows_skipped_no_tns_day": diag["windows_no_tns_day"],
        "fills": diag["fills"], "fill_hour_mismatch": diag["fill_hour_mismatch"],
        "fills_out_of_window": diag["fills_out_of_window"],
        "band_contracts_sided": float(S.sum()), "band_contracts_total": float(Qb.sum()),
        "band_side_source_share": {k.replace("Q_", ""): v / qtot for k, v in qsum.items()},
        "band_side_source_share_by_week": side_by_week,
        "joint": joint, "joint_week1": per_week[1], "joint_week2": per_week[2],
        "hours": hours, "blocks": blocks,
        "best_block": top["block"], "worst_block": bot["block"],
        "tick_dropped": {"blocks": blocks_x, "joint": joint_x},
        "weekend": wk,
        "stability": {"spearman_hour_edges_w1_w2": _f(rho), "spearman_p": _f(rho_p),
                      "block_sign_agreement": f"{sign_agree} of {len(blocks)}"},
    }
    return out


def baseline_check(win: pl.DataFrame) -> dict | None:
    """6-hour blocks on the census's window range against its saved JSON (same sides)."""
    if not BASELINE.exists():
        return None
    reg = json.loads(BASELINE.read_text())["regimes"][0]
    lo, hi = reg["first_window"], reg["last_window"]
    w = win.filter((pl.col("window_start") >= lo) & (pl.col("window_start") <= hi))
    hour6 = ((w["window_start"] // 3600) % 24) // 6
    # the census's by_hour buckets are over all taker fills (no price band), so compare
    # all-price sided sums (P_all, S_all), which are the same fills and sides
    w = w.with_columns(b=hour6).group_by("b").agg(P=pl.col("P_all").sum(),
                                                 S=pl.col("S_all").sum(),
                                                 n=pl.len()).sort("b")
    rows = []
    max_p, max_s = 0.0, 0.0
    for (lab, st), r in zip(reg["by_hour"], w.iter_rows(named=True), strict=True):
        dp = abs(r["P"] - st["pnl"]) / max(abs(st["pnl"]), 1.0)
        ds = abs(r["S"] - st["shares"]) / max(abs(st["shares"]), 1.0)
        max_p, max_s = max(max_p, dp), max(max_s, ds)
        rows.append({"block": lab, "mine_edge_c": _f(100 * r["P"] / r["S"]) if r["S"] else None,
                     "census_edge_c": _f(st["edge_c"]), "rel_diff_pnl": _f(dp),
                     "rel_diff_shares": _f(ds)})
    return {"range": [lo, hi], "census_windows": reg["n_windows"],
            "my_windows": w["n"].sum(), "max_rel_diff_pnl": _f(max_p),
            "max_rel_diff_shares": _f(max_s), "blocks": rows}


# ---- main --------------------------------------------------------------------------------

def _clean(x):
    """Recursively make a result JSON-safe: NaN and inf become null, numpy scalars plain."""
    if isinstance(x, dict):
        return {k: _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, (np.bool_, bool)):
        return bool(x)
    if isinstance(x, (int, np.integer)):
        return int(x)
    if isinstance(x, (float, np.floating)):
        return _f(x)
    return x


def _hour_line(r: dict) -> str:
    return (f"    {r['label']}  n={r['windows']:>4} edge {r['edge_c']:+7.2f}c "
            f"[{r['lo_c']:+7.2f},{r['hi_c']:+7.2f}] day[{r['day_lo_c']:+7.2f},{r['day_hi_c']:+7.2f}] "
            f"p={r['p']:.3f} q={r.get('q', float('nan')):.3f} "
            f"w1 {r['edge_w1']:+7.2f} w2 {r['edge_w2']:+7.2f} "
            f"ctr/day {r['band_contracts_per_day']:>8,.0f} $/day {r['band_usd_per_day']:>9,.0f} "
            f"tick {r['tick_share'] if r['tick_share'] is not None else float('nan'):.0%}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--products", default=",".join(PRODUCTS))
    ap.add_argument("--json", default=str(ROOT / "reports" / "time_of_day_edge.json"))
    ap.add_argument("--perms", type=int, default=5000)
    ap.add_argument("--reps", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=20261207)
    a = ap.parse_args(argv)

    rcfg = loader.load("research")
    cfg = loader.load("live_us")
    root = Path(cfg["record"]["data_root"])
    if not root.is_absolute():
        root = ROOT / root
    params = CensusParams.from_config(rcfg)

    results, wins, checks = {}, {}, None
    for i, product in enumerate([p.strip() for p in a.products.split(",") if p.strip()]):
        print(f"[{product}] reading windows and fills ...", file=sys.stderr, flush=True)
        win, diag = product_windows(root, product, rcfg, cfg)
        res = analyse(product, win, diag, a.perms, a.reps, a.seed + 1000 * i)
        results[product] = res
        wins[product] = win
        if product == BASE_PRODUCT:
            checks = baseline_check(win)

    # Benjamini-Hochberg across the testable families
    tested = [p for p, r in results.items() if r["tested"]]
    hour_keys = [(p, i) for p in tested for i in range(N_HOURS)]
    block_keys = [(p, i) for p in tested for i in range(N_HOURS // BLOCK_H)]
    q_hour = bh([results[p]["hours"][i]["p"] for p, i in hour_keys])
    q_block = bh([results[p]["blocks"][i]["p"] for p, i in block_keys])
    q_joint = bh([results[p]["joint"]["p_strat"] for p in tested])
    for (p, i), q in zip(hour_keys, q_hour, strict=True):
        results[p]["hours"][i]["q"] = q
    for (p, i), q in zip(block_keys, q_block, strict=True):
        results[p]["blocks"][i]["q"] = q
    for p, q in zip(tested, q_joint, strict=True):
        results[p]["joint"]["q_bh"] = q

    doc = {
        "question": "Hour-of-day (UTC) and weekend effects in the maker edge, Polymarket US "
                    "crypto Up/Down",
        "band": {"p_range": [0.2, 0.8], "min_seconds_left": params.target_min_seconds_left},
        "week1": f"trading days up to {WEEK1_LAST_DAY}", "week2": "later trading days",
        "family_sizes": {"hour_tests": len(hour_keys), "block_tests": len(block_keys),
                         "joint_tests": len(tested)},
        "bonferroni_hour_threshold": 0.05 / max(len(hour_keys), 1),
        "perms": a.perms, "reps": a.reps, "seed": a.seed,
        "products": results, "census_check_btc5m": checks,
    }
    out = Path(a.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(_clean(doc), indent=2))

    for p, r in results.items():
        j, w1, w2 = r["joint"], r["joint_week1"], r["joint_week2"]
        print(f"\n== {p}: {r['status']}; windows {r['windows']}, fills {r['fills']:,}, "
              f"sided band contracts {r['band_contracts_sided']:,.0f}, "
              f"hour mismatches {r['fill_hour_mismatch']}, out-of-window fills "
              f"{r['fills_out_of_window']}")
        print("   sides in band: " + ", ".join(f"{k} {v:.1%}" for k, v in
                                               r["band_side_source_share"].items()))
        if r["tested"]:
            print(f"   joint p strat {j['p_strat']:.4f} (q {j['q_bh']:.4f}), pooled "
                  f"{j['p_pooled']:.4f}; week1 {w1['p_strat']:.4f}, week2 {w2['p_strat']:.4f}; "
                  f"tick dropped {r['tick_dropped']['joint']['p_strat']:.4f}")
            print(f"   hour rank corr w1 vs w2 {r['stability']['spearman_hour_edges_w1_w2']}; "
                  f"block signs agree {r['stability']['block_sign_agreement']}")
        for hr in r["hours"]:
            print(_hour_line(hr))
        for b in r["blocks"]:
            print(f"   block {b['block']} edge {b['edge_c']:+7.2f}c [{b['lo_c']:+7.2f},"
                  f"{b['hi_c']:+7.2f}] p={b['p']:.3f} q={b.get('q', float('nan')):.3f} "
                  f"w1 {b['edge_w1']:+7.2f} w2 {b['edge_w2']:+7.2f} "
                  f"ctr/day {b['band_contracts_per_day']:,.0f} $/day {b['band_usd_per_day']:,.0f}")
        wk = r["weekend"]
        print(f"   weekend {wk.get('weekend_c', float('nan')):+.2f}c vs weekday "
              f"{wk.get('weekday_c', float('nan')):+.2f}c; diff {wk.get('diff_c', float('nan')):+.2f}c "
              f"[{wk.get('diff_day_lo_c', float('nan')):+.2f},{wk.get('diff_day_hi_c', float('nan')):+.2f}] (day)")
    if checks:
        print(f"\nbaseline check btc-5m: max rel diff pnl {checks['max_rel_diff_pnl']}, "
              f"shares {checks['max_rel_diff_shares']}, windows {checks['my_windows']} "
              f"vs census {checks['census_windows']}")
    print(f"\nJSON written to {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
