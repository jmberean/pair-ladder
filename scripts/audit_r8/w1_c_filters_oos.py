"""W1-c: out-of-sample re-ranking of quote filters (BTC 5m, Polymarket US).

Read-only on data/. Run: uv run python scripts/audit_r8/w1_c_filters_oos.py

Part A, fill-free (no fill model): every 5 s grid point with t_left in [60, 240] s (the
live quoting range), for both sides, is a placement at the last Time & Sales print (age
<= 10 s). Outcome y = side-signed settlement minus the placement price, cents (bid: up - p;
ask: p - up). Scores, all signed so that larger means "with us":
  trend  : 60 s change of the print, s * (p_t - p_{t-60})            (guard: block if <= -3c)
  kz     : index vs K in bp, s * (I_t - K) / K                    (block if < 0)
  comb   : trend / sd_trend + kz / sd_kz                              (equal weight, train sd)
  fav    : implied probability of our side, imp = p (bid) or 1 - p (ask); block if < 0.5
  early  : -t_left (skip the earliest seconds of the window first)
  random : uniform (null)
Leave-one-day-out: thresholds for matched skip rates (25%) come from the other days; the
held-out day is scored. Lift = mean(y | kept) - mean(y | all placements), per day, pooled
with a day-clustered cluster-t (days). Index needs data/us/asset_prices (ends Dec 6 22:00),
so the kz and comb rules use the days with an index (Nov 22 to Dec 6); trend and fav use all
T&S days (Nov 22 to Dec 7). Prints are not quotes: this measures directional value, not fills.

Part B, live fills (315 maker fills, Dec 7 and 8): the same rules on the live features
(trend from recorded book mids, index vs K from the fill record). Train on Dec 7, test on
Dec 8 (matched skip 25%), and the fixed rules on all fills. Outcome: settle, held to close.
"""

from __future__ import annotations

import datetime as _dt
import glob
import sys
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts" / "audit_r8"))

from census.stats import cluster_t_ratio  # noqa: E402

MARKETS = str(ROOT / "data" / "us" / "btc-5m" / "markets" / "date=*" / "*.parquet")
TNS = str(ROOT / "data" / "us" / "btc-5m" / "tns" / "date=*" / "*.parquet")
ASSET = str(ROOT / "data" / "us" / "asset_prices" / "btc" / "*.parquet")
SKIP = 0.25
rng = np.random.default_rng(20261208)


def day_label(d: int) -> str:
    return _dt.datetime.fromtimestamp(d * 86400, _dt.UTC).strftime("%m-%d")


def cl_ci(num_w: np.ndarray, den_w: np.ndarray):
    if len(num_w) < 2:
        return float("nan"), float("nan"), float("nan")
    th, lo, hi, _ = cluster_t_ratio(num_w, den_w)
    return th, lo, hi


def load_markets() -> pl.DataFrame:
    df = pl.concat([pl.read_parquet(f).select("slug", "window_start", "window_end", "up_won")
                    for f in sorted(glob.glob(MARKETS))], how="diagonal_relaxed")
    return (df.unique("slug", keep="first").filter(pl.col("up_won").is_not_null())
            .with_columns(ws=pl.col("window_start").cast(pl.Int64), we=pl.col("window_end").cast(pl.Int64),
                          up=pl.col("up_won").cast(pl.Float64)).sort("ws"))


def load_index() -> dict[int, float]:
    """Official 1 s index (rolling 60-print average) keyed by epoch second."""
    fs = sorted(glob.glob(ASSET))
    df = pl.concat([pl.read_parquet(f).select("t", "close") for f in fs])
    return dict(zip(df["t"].to_list(), df["close"].to_list()))


def build_placements(mk: pl.DataFrame, idx: dict[int, float]) -> pl.DataFrame:
    tns = pl.concat([pl.read_parquet(f).select("ts_ns", "slug", "price") for f in sorted(glob.glob(TNS))],
                    how="diagonal_relaxed").with_columns(t=pl.col("ts_ns").cast(pl.Float64) / 1e9).sort(["slug", "t"])
    pm = {slug: (g["t"].to_numpy(), g["price"].to_numpy()) for (slug,), g in tns.group_by(["slug"], maintain_order=True)}

    def last_print(ts, ps, q):
        i = np.searchsorted(ts, q, side="right") - 1
        ok = (i >= 0) & ((q - ts[np.maximum(i, 0)]) <= 10.0)
        return np.where(ok, ps[np.maximum(i, 0)], np.nan)

    recs = []
    for r in mk.iter_rows(named=True):
        if r["slug"] not in pm:
            continue
        ws, we, up = r["ws"], r["we"], r["up"]
        K = idx.get(ws - 1)
        ts, ps = pm[r["slug"]]
        grid = np.arange(ws + 60, we - 60 + 1, 5, dtype=float)
        if grid.size == 0:
            continue
        p_t = last_print(ts, ps, grid)
        p_60 = last_print(ts, ps, grid - 60.0)
        if K is not None:
            I_t = np.array([idx.get(int(t), np.nan) for t in grid])
            kz = (I_t - K) / K * 1e4
        else:
            kz = np.full(grid.size, np.nan)
        for j in range(grid.size):
            if np.isnan(p_t[j]):
                continue
            for side in (1.0, -1.0):  # bid (buy Up), ask (sell Up)
                imp = p_t[j] if side > 0 else 1 - p_t[j]
                y = (up - p_t[j]) * 100 if side > 0 else (p_t[j] - up) * 100
                tr = (p_t[j] - p_60[j]) * 100 if not np.isnan(p_60[j]) else np.nan
                recs.append((r["slug"], ws // 86400, side, float(we - grid[j]), float(p_t[j]), float(imp),
                             float(y), float(side * tr) if not np.isnan(tr) else np.nan,
                             float(side * kz[j]) if not np.isnan(kz[j]) else np.nan))
    cols = ["slug", "day", "side", "t_left", "p", "imp", "y", "trend_w", "kz_w"]
    out = pl.DataFrame(recs, schema=cols, orient="row")
    return out.with_columns(pl.col("trend_w", "kz_w").fill_nan(None))


def score_rules(df: pl.DataFrame, sd_tr: float, sd_kz: float) -> pl.DataFrame:
    return df.with_columns(
        fav=pl.col("imp") - 0.5,
        early=-pl.col("t_left"),
        comb=pl.col("trend_w") / sd_tr + pl.col("kz_w") / sd_kz,
        random=pl.Series(rng.random(df.height)),
    )


RULES = {
    # name: (score column, fixed keep rule or None)
    "trend guard (3c/60s)": ("trend_w", lambda d: (d["trend_w"] > -3.0).fill_null(True).to_numpy()),
    "index vs K (wrong side)": ("kz_w", lambda d: (d["kz_w"] >= 0.0).fill_null(True).to_numpy()),
    "comb trend+kz": ("comb", None),
    "trend (matched)": ("trend_w", None),
    "index vs K (matched)": ("kz_w", None),
    "favourite side": ("imp", lambda d: (d["imp"] >= 0.5).to_numpy()),
    "early-window skip": ("early", None),
    "random (null)": ("random", None),
}


def run_lodo(df: pl.DataFrame, rules: dict, label: str) -> None:
    days = sorted(df["day"].unique().to_list())
    print(f"\n{label}: days {len(days)}, placements {df.height}")
    print(f"  {'rule':<26} {'skip%':>6} {'kept y':>8} {'skip y':>8} {'lift c/pl':>10} {'[95% day-cluster]':>22}")
    for name, (col, fixed) in rules.items():
        per_day_lift, per_day_n, skip_pl, kept_pl = [], [], [], []
        ks, ss, wins_k, wins_all = [], [], [], []
        for d in days:
            tr_df = df.filter(pl.col("day") != d)
            te = df.filter(pl.col("day") == d)
            if te.height == 0:
                continue
            if fixed is not None:
                keep = fixed(te)
            else:
                thr = np.nanquantile(tr_df[col].drop_nulls().to_numpy(), SKIP)
                sc = te[col].to_numpy()
                keep = np.isnan(sc) | (sc > thr)
            y = te["y"].to_numpy()
            kp = np.asarray(keep, dtype=bool)
            if kp.sum() == 0 or (~kp).sum() == 0:
                continue
            per_day_lift.append(y[kp].mean() - y.mean())
            per_day_n.append(1)
            ks.append(y[kp].sum()); ss.append(y[~kp].sum())
            skip_pl.append(y[~kp].mean()); kept_pl.append(y[kp].mean())
            # window-clustered lift on this day
            sl = te["slug"].to_numpy()
            ws_ids = {w: i for i, w in enumerate(np.unique(sl))}
            wid = np.array([ws_ids[w] for w in sl])
            n_kept = np.bincount(wid, weights=(kp * y), minlength=len(ws_ids))
            n_all = np.bincount(wid, minlength=len(ws_ids)).astype(float)
            wins_k.append(n_kept); wins_all.append(n_all)
        if not per_day_lift:
            continue
        skip_rate = 100 * (1 - sum(len(x) for x in [0]) ) if False else None
        # skip rate and kept/skip means pooled over held-out days
        tot_n = df.height
        pooled_keep = []
        pooled_skip = []
        for d in days:
            te = df.filter(pl.col("day") == d)
            tr_df = df.filter(pl.col("day") != d)
            if te.height == 0:
                continue
            if fixed is not None:
                keep = np.asarray(fixed(te), dtype=bool)
            else:
                thr = np.nanquantile(tr_df[col].drop_nulls().to_numpy(), SKIP)
                sc = te[col].to_numpy()
                keep = np.isnan(sc) | (sc > thr)
            pooled_keep.append(keep)
        skip_pct = 100 * (1 - np.concatenate(pooled_keep).mean())
        th, lo, hi = cl_ci(np.array(per_day_lift), np.ones(len(per_day_lift)))
        wk = np.concatenate(wins_k); wa = np.concatenate(wins_all)
        # window-clustered ratio: kept sum over kept n minus all mean (linearised via cluster_t on per-window lift)
        k_mean = sum(ks) / max(1, sum(len(x) for x in [1]) ) if False else None
        wl_num = np.array([kk - 0 for kk in wk])
        # per window: kept y sum and kept n; use cluster_t on (kept_sum - kept_frac*all_sum) for all windows
        print(f"  {name:<26} {skip_pct:>5.1f}% {np.mean(kept_pl):>+8.2f} {np.mean(skip_pl):>+8.2f} "
              f"{th:>+10.2f} [{lo:>+8.2f}, {hi:>+8.2f}] (days {len(per_day_lift)})")


def main() -> None:
    mk = load_markets()
    idx = load_index()
    df = build_placements(mk, idx)
    print(f"placements: {df.height} ({df.filter(pl.col('side') > 0).height} bid, {df.filter(pl.col('side') < 0).height} ask), "
          f"windows {df['slug'].n_unique()}, days {sorted(set(df['day'].to_list()))[0]} to {sorted(set(df['day'].to_list()))[-1]} (index-days only where kz_w not null)")
    # standardisation from all placements with the signal (small look-ahead for sd only; immaterial)
    sd_tr = float(df["trend_w"].drop_nulls().std())
    sd_kz = float(df["kz_w"].drop_nulls().std())
    df = score_rules(df, sd_tr, sd_kz)
    # Part A1: all days with trend (T&S), rules needing only trend/imp/t_left
    a1 = df.filter(pl.col("trend_w").is_not_null())
    rules_a1 = {k: v for k, v in RULES.items() if k in ("trend guard (3c/60s)", "trend (matched)", "favourite side", "random (null)")}
    run_lodo(a1, rules_a1, "PART A1 fill-free, all T&S days, trend/fav/early/random")
    # Part A2: days with index (kz), 15 days
    a2 = df.filter(pl.col("kz_w").is_not_null() & pl.col("trend_w").is_not_null())
    rules_a2 = {k: v for k, v in RULES.items() if k not in ("trend guard (3c/60s)", "early-window skip", "trend (matched)")}
    run_lodo(a2, rules_a2, "PART A2 fill-free, index days (kz, comb, matched skip 25%)")
    # Part A3: for reference, the same rules as their skip rates on the full placement set
    print("\n  Side split, index-days, trend guard (fixed -3c) and index rule (fixed):")
    for nm, fx in (("trend", a2["trend_w"] > -3.0), ("kz>=0", a2["kz_w"] >= 0.0)):
        for sd in (1.0, -1.0):
            sub = a2.filter(pl.col("side") == sd)
            keep = sub.select(fx.alias("k"))["k"] if False else (sub["trend_w"] > -3.0 if nm == "trend" else sub["kz_w"] >= 0.0)
            y = sub["y"].to_numpy(); kp = keep.to_numpy()
            print(f"    {nm:<6} side {'bid' if sd > 0 else 'ask'}: skip {100*(1-kp.mean()):5.1f}% | y kept {y[kp].mean():+6.2f}c  skipped {y[~kp].mean():+6.2f}c  (n={len(y)})")

    # Part B: live fills
    import w1_live_fills as lf  # noqa: E402

    from strategy.live import kpi  # noqa: E402
    print("\n=== PART B: live maker fills (315), features from the recorded book and the fill record ===")
    fills_raw = lf.read_jsonl("fills_*.jsonl")
    events = lf.read_jsonl("events_*.jsonl")
    decisions = lf.read_jsonl("decisions_*.jsonl")
    books, _ = lf.load_books_merged(decisions)
    up = dict(lf.load_market_outcomes())
    for e in events:
        if e.get("kind") in ("window_result", "settled_carryover") and e.get("slug") and e.get("up_won") is not None:
            up.setdefault(e["slug"], bool(e["up_won"]))
    rows = []
    for f in fills_raw:
        if f.get("kind") != "fill" or f.get("exit") or kpi.is_ghost(f):
            continue
        if f["slug"] not in up:
            continue
        s = 1.0 if f["side"] == "bid" else -1.0
        price = float(f["price"])
        t = float(f["t"])
        tr = lf.trend_60s(books, f["slug"], t)
        kz = f.get("spot_to_k_bp")
        rows.append({
            "slug": f["slug"], "day": int(f["window_start"]) // 86400, "side": s, "t_left": float(f["t_to_close"]),
            "p": price, "imp": price if s > 0 else 1 - price,
            "y": s * (up[f["slug"]] - price) * 100,
            "trend_w": None if tr is None else s * tr * 100,
            "kz_w": None if kz is None else s * float(kz),
        })
    live = pl.DataFrame(rows)
    print(f"  fills with settlement: {live.height} in {live['slug'].n_unique()} windows; "
          f"days {sorted(set(live['day'].to_list()))}")
    lt = live.filter(pl.col("trend_w").is_not_null() & pl.col("kz_w").is_not_null())
    lt = score_rules(lt, sd_tr, sd_kz)
    print(f"  with trend and index: {lt.height} fills")
    # Train on Dec 7 (window day 20,426 = 2026-12-07), test on Dec 8
    d7 = 1796601600 // 86400
    d8 = d7 + 1
    tr_part = lt.filter(pl.col("day") == d7)
    te_part = lt.filter(pl.col("day") == d8)
    print(f"  train Dec 7: {tr_part.height} fills; test Dec 8: {te_part.height} fills")
    print(f"  non-null comb: train {tr_part['comb'].drop_nulls().len()}, test {te_part['comb'].drop_nulls().len()}; "
          f"trend_w null in lt: {lt['trend_w'].null_count()}, kz_w null: {lt['kz_w'].null_count()}")
    print("  Out of sample: trained on Dec 7, scored on Dec 8. Quantile rules skip the worst SKIP share")
    print(f"  {'rule':<26} {'skip%':>6} {'Dec8 kept y':>12} {'Dec8 skip y':>12} {'lift c/fill':>12}")
    for skip_share in (0.25, 0.41):
        for name, (col, fixed) in RULES.items():
            if name == "random (null)" or col not in ("trend_w", "kz_w", "comb", "imp", "early"):
                continue
            if fixed is not None and skip_share != 0.25:
                continue
            if fixed is not None:
                keep_te = np.asarray(fixed(te_part), dtype=bool)
                lab = "fixed"
            else:
                thr = np.nanquantile(tr_part[col].drop_nulls().to_numpy(), skip_share)
                sc = te_part[col].to_numpy()
                keep_te = np.isnan(sc) | (sc > thr)
                lab = f"matched {int(skip_share*100)}%"
            y = te_part["y"].to_numpy()
            if keep_te.sum() == 0 or (~keep_te).sum() == 0:
                continue
            lift = y[keep_te].mean() - y.mean()
            print(f"  {name:<26} {100*(1-keep_te.mean()):>5.1f}% {y[keep_te].mean():>+12.2f} {y[~keep_te].mean():>+12.2f} {lift:>+12.2f}  ({lab})")
    print("\n  Fixed rules on all live fills with trend and index (both days, no fitting):")
    for name, (col, fixed) in RULES.items():
        if fixed is None or name == "random (null)":
            continue
        keep = np.asarray(fixed(lt), dtype=bool)
        y = lt["y"].to_numpy()
        if keep.sum() == 0 or (~keep).sum() == 0:
            continue
        slugs = lt["slug"].to_numpy()
        ids = {w: i for i, w in enumerate(np.unique(slugs))}
        wid = np.array([ids[w] for w in slugs])
        G = len(ids)
        num_all = np.bincount(wid, weights=y, minlength=G)
        cnt_all = np.bincount(wid, minlength=G).astype(float)
        num_k = np.bincount(wid, weights=y * keep, minlength=G)
        cnt_k = np.bincount(wid, weights=keep.astype(float), minlength=G)
        # linearised window-clustered lift: kept mean minus all mean
        th_k, lo_k, hi_k = cl_ci(num_k, cnt_k)
        d_lin = (num_k.sum() / cnt_k.sum()) - (num_all.sum() / cnt_all.sum())
        # cluster score of (kept sum - kept_frac * all sum) per window
        frac = cnt_k.sum() / cnt_all.sum()
        z = num_k - frac * num_all - (cnt_k - frac * cnt_all) * (num_all.sum() / cnt_all.sum())
        se = np.sqrt(G / (G - 1) * np.sum(z ** 2)) / cnt_all.sum() if G > 1 else float("nan")
        from scipy import stats as _st
        tcrit = _st.t.ppf(0.975, G - 1) if G > 1 else float("nan")
        print(f"  {name:<26} skip {100*(1-keep.mean()):5.1f}%  kept y {num_k.sum()/cnt_k.sum():+7.2f}c  "
              f"skipped y {(num_all.sum()-num_k.sum())/(cnt_all.sum()-cnt_k.sum()):+7.2f}c  lift {d_lin:+6.2f} "
              f"[{d_lin - tcrit*se:+6.2f}, {d_lin + tcrit*se:+6.2f}] G={G} n={len(y)}")


if __name__ == "__main__":
    main()
