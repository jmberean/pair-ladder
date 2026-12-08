"""W1 Part 2: 17-day BTC 5m Favourite-Longshot Bias (FLB) & calibration audit vs live direction.

Read-only on data/. Uses:
  - data/us/btc-5m/markets/date=*/*.parquet
  - data/us/btc-5m/tns/date=*/*.parquet
  - data/live_us/live/{fills,events}_*.jsonl (for direct live comparison)

Computes window-clustered 95% t-intervals (census.stats.cluster_t_ratio) on:
  1) Fixed 5-second time grid (last T&S print within 10s), split by t_left > 60s vs <= 60s
     and finer t_left buckets, across Nov 21-29, Nov 30-Dec 5, Dec 6-7, and ALL 17d.
  2) Asymmetry check: Low band [0.10, 0.30] vs High band [0.70, 0.90] separately,
     checking market up_rate vs implied mid (directional drift vs true FLB).
  3) Comparison to live maker fills through 85164 (39 windows).
"""

from __future__ import annotations

import glob
import json
import math
import sys
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.stats import cluster_t_ratio  # noqa: E402

MARKETS_GLOB = str(ROOT / "data" / "us" / "btc-5m" / "markets" / "date=*" / "*.parquet")
TNS_GLOB = str(ROOT / "data" / "us" / "btc-5m" / "tns" / "date=*" / "*.parquet")
LIVE = ROOT / "data" / "live_us" / "live"


def load_markets() -> pl.DataFrame:
    files = sorted(glob.glob(MARKETS_GLOB))
    parts = [
        pl.read_parquet(f).select("slug", "window_start", "window_end", "up_won")
        for f in files
    ]
    df = (
        pl.concat(parts, how="diagonal_relaxed")
        .unique("slug", keep="first")
        .filter(pl.col("up_won").is_not_null())
        .with_columns(
            ws=pl.col("window_start").cast(pl.Int64),
            we=pl.col("window_end").cast(pl.Int64),
            up=pl.col("up_won").cast(pl.Float64),
        )
        .sort("ws")
    )
    return df


def load_tns() -> pl.DataFrame:
    files = sorted(glob.glob(TNS_GLOB))
    parts = [
        pl.read_parquet(f).select("ts_ns", "slug", "price", "qty")
        for f in files
    ]
    df = pl.concat(parts, how="diagonal_relaxed").with_columns(
        t_s=(pl.col("ts_ns").cast(pl.Float64) / 1e9)
    )
    return df.sort(["slug", "t_s"])


def build_5s_grid(mkts: pl.DataFrame, tns: pl.DataFrame) -> pl.DataFrame:
    """For each settled market covered by TNS, sample every 5s (ws+5 .. we-5) with last print <= t (age <= 10s)."""
    tns_slugs = set(tns["slug"].unique().to_list())
    m_cov = mkts.filter(pl.col("slug").is_in(list(tns_slugs)))

    # Group TNS by slug for fast numpy searchsorted
    grid_slugs = []
    grid_tleft = []
    grid_p = []
    grid_up = []
    grid_ws = []

    tns_map = {}
    for (slug,), g in tns.group_by(["slug"], maintain_order=True):
        tns_map[slug] = (g["t_s"].to_numpy(), g["price"].to_numpy())

    for row in m_cov.iter_rows(named=True):
        slug = row["slug"]
        ws, we, up = row["ws"], row["we"], row["up"]
        ts, ps = tns_map[slug]
        grid = np.arange(ws + 5, we, 5, dtype=float)  # 5..295s elapsed -> t_left 295..5s
        idx = np.searchsorted(ts, grid, side="right") - 1
        ok = (idx >= 0) & ((grid - ts[np.maximum(idx, 0)]) <= 10.0)
        if not np.any(ok):
            continue
        g_ok = grid[ok]
        p_ok = ps[idx[ok]]
        grid_slugs.extend([slug] * len(g_ok))
        grid_tleft.extend((we - g_ok).tolist())
        grid_p.extend(p_ok.tolist())
        grid_up.extend([up] * len(g_ok))
        grid_ws.extend([ws] * len(g_ok))

    return pl.DataFrame(
        {
            "slug": grid_slugs,
            "ws": grid_ws,
            "t_left": grid_tleft,
            "p": grid_p,
            "up": grid_up,
        }
    )


def eval_cluster_edge(df: pl.DataFrame, expr_num: str, label: str, extra_cols: bool = False) -> None:
    if df.height == 0:
        print(f"  {label:<45} EMPTY")
        return
    g = df.group_by("slug").agg(
        num=pl.col("num").sum(),
        den=pl.col("den").sum(),
        up_mean=pl.col("up").mean(),
        p_mean=pl.col("p").mean(),
    )
    num_w = g["num"].to_numpy()
    den_w = g["den"].to_numpy()
    theta, lo, hi, df_g = cluster_t_ratio(num_w, den_w)
    se = (hi - theta) / 1.96 if np.isfinite(hi) else float("nan")
    t_stat = theta / se if (np.isfinite(se) and se > 0) else float("nan")
    # Also compute exact t-stat from CR1 SE
    G = len(num_w)
    S = den_w.sum()
    if G >= 2 and S > 0:
        resid = num_w - theta * den_w
        se_cr1 = math.sqrt(G / (G - 1) * float(np.sum(resid**2))) / S
        t_stat = theta / se_cr1 if se_cr1 > 0 else float("nan")
    extra = ""
    if extra_cols:
        extra = f" | mean_p={df['p'].mean():.4f} up_rate={df['up'].mean():.4f}"
    print(
        f"  {label:<45} n={df.height:>6} G={G:>4} | {theta*100:>+6.2f}c [{lo*100:>+6.2f}, {hi*100:>+6.2f}] t={t_stat:>+5.2f}{extra}"
    )


def main():
    mkts = load_markets()
    tns = load_tns()
    print(f"Loaded {mkts.height} settled BTC 5m markets, {tns.height:,} T&S prints.")
    grid = build_5s_grid(mkts, tns)
    n_win = grid["slug"].n_unique()
    print(f"Built 5s grid: {grid.height:,} snapshots across {n_win} settled windows.\n")

    # Add regime/date tags
    t_w1_end = int(datetime(2026, 11, 30, 0, 0, tzinfo=UTC).timestamp())
    t_w2_end = int(datetime(2026, 12, 6, 0, 0, tzinfo=UTC).timestamp())
    grid = grid.with_columns(
        period=pl.when(pl.col("ws") < t_w1_end)
        .then(pl.lit("W1 (Nov21-29)"))
        .when(pl.col("ws") < t_w2_end)
        .then(pl.lit("W2 (Nov30-Dec05)"))
        .otherwise(pl.lit("Dec06-07")),
        sym_fav=pl.when(pl.col("p") >= 0.5)
        .then(pl.col("up") - pl.col("p"))
        .otherwise(pl.col("p") - pl.col("up")),
        up_minus_p=pl.col("up") - pl.col("p"),
    )

    print("=== 1. SYMMETRIC FAVOURITE EDGE (SymFav = buying Fav / selling Longshot vs p) ===")
    print("  Primary Band [0.10, 0.30] U [0.70, 0.90]:")
    pri = grid.filter(((pl.col("p") >= 0.10) & (pl.col("p") <= 0.30)) | ((pl.col("p") >= 0.70) & (pl.col("p") <= 0.90)))
    pri = pri.with_columns(num=pl.col("sym_fav"), den=pl.lit(1.0))

    eval_cluster_edge(pri.filter(pl.col("t_left") > 60), "sym_fav", "ALL 17d, t_left > 60s")
    for p_name in ("W1 (Nov21-29)", "W2 (Nov30-Dec05)", "Dec06-07"):
        eval_cluster_edge(pri.filter((pl.col("t_left") > 60) & (pl.col("period") == p_name)), "sym_fav", f"  {p_name}, t_left > 60s")

    eval_cluster_edge(pri.filter(pl.col("t_left") <= 60), "sym_fav", "ALL 17d, t_left <= 60s")
    for p_name in ("W1 (Nov21-29)", "W2 (Nov30-Dec05)", "Dec06-07"):
        eval_cluster_edge(pri.filter((pl.col("t_left") <= 60) & (pl.col("period") == p_name)), "sym_fav", f"  {p_name}, t_left <= 60s")

    print("\n  Finer t_left buckets (ALL 17d, Primary Band):")
    for lo_t, hi_t, lbl in [(240, 301, "240-300s (0-60s elapsed)"), (180, 240, "180-240s"), (120, 180, "120-180s"), (60, 120, "60-120s"), (0, 60, "<=60s")]:
        sub = pri.filter((pl.col("t_left") > lo_t) & (pl.col("t_left") <= hi_t)) if lo_t > 0 else pri.filter(pl.col("t_left") <= 60)
        eval_cluster_edge(sub, "sym_fav", f"  t_left {lbl}")

    print("\n  Wide Band [0.05, 0.40] U [0.60, 0.95] & Extreme [0.01, 0.10) U (0.90, 0.99]:")
    wide = grid.filter(((pl.col("p") >= 0.05) & (pl.col("p") <= 0.40)) | ((pl.col("p") >= 0.60) & (pl.col("p") <= 0.95))).with_columns(num=pl.col("sym_fav"), den=pl.lit(1.0))
    ext = grid.filter(((pl.col("p") >= 0.01) & (pl.col("p") < 0.10)) | ((pl.col("p") > 0.90) & (pl.col("p") <= 0.99))).with_columns(num=pl.col("sym_fav"), den=pl.lit(1.0))
    eval_cluster_edge(wide.filter(pl.col("t_left") > 60), "sym_fav", "Wide [0.05..0.40,0.60..0.95] t_left > 60s")
    eval_cluster_edge(wide.filter(pl.col("t_left") <= 60), "sym_fav", "Wide [0.05..0.40,0.60..0.95] t_left <= 60s")
    eval_cluster_edge(ext.filter(pl.col("t_left") > 60), "sym_fav", "Extreme [0.01..0.10,0.90..0.99] t_left > 60s")
    eval_cluster_edge(ext.filter(pl.col("t_left") <= 60), "sym_fav", "Extreme [0.01..0.10,0.90..0.99] t_left <= 60s")

    print("\n=== 2. DIRECTIONAL CALIBRATION ASYMMETRY (Low [0.10,0.30] vs High [0.70,0.90]) ===")
    print("  (up_won - p): positive means Up outperformed implied price")
    for p_name in ("ALL 17d", "W1 (Nov21-29)", "W2 (Nov30-Dec05)", "Dec06-07"):
        sub_p = pri if p_name == "ALL 17d" else pri.filter(pl.col("period") == p_name)
        low_s = sub_p.filter((pl.col("t_left") > 60) & (pl.col("p") <= 0.30)).with_columns(num=pl.col("up_minus_p"), den=pl.lit(1.0))
        high_s = sub_p.filter((pl.col("t_left") > 60) & (pl.col("p") >= 0.70)).with_columns(num=pl.col("up_minus_p"), den=pl.lit(1.0))
        eval_cluster_edge(low_s, "up_minus_p", f"{p_name} Low [0.10,0.30] (>60s)", extra_cols=True)
        eval_cluster_edge(high_s, "up_minus_p", f"{p_name} High [0.70,0.90] (>60s)", extra_cols=True)

    # Check live-session hours (Dec 7 15:30 UTC - Dec 8 15:15 UTC) on ALL settled BTC 5m markets!
    print("\n=== 3. OVERALL UP_WON BASE RATE IN LIVE-PILOT HOURS VS 17-DAY HISTORY ===")
    t_live_start = int(datetime(2026, 12, 7, 15, 30, tzinfo=UTC).timestamp())
    m_17d = mkts.filter(pl.col("ws") < t_live_start)
    m_live_period = mkts.filter(pl.col("ws") >= t_live_start)
    print(f"  Pre-pilot 17d ({m_17d.height} windows): up_won rate = {m_17d['up'].mean():.4f}")
    print(f"  Live-pilot span Dec7 15:30z-Dec8 15:15z ({m_live_period.height} windows): up_won rate = {m_live_period['up'].mean():.4f}")

    # Live fills comparison: exact windows where we traded
    events = [json.loads(line) for p in sorted(LIVE.glob("events_*.jsonl")) for line in p.read_text().splitlines() if line.strip()]
    fills = [json.loads(line) for p in sorted(LIVE.glob("fills_*.jsonl")) for line in p.read_text().splitlines() if line.strip() and json.loads(line).get("kind") == "fill"]
    makers = [r for r in fills if not r.get("exit") and not r.get("ghost") and r.get("t_src") != "ghost"]
    up_won_map = {e["slug"]: bool(e["up_won"]) for e in events if e.get("kind") in ("window_result", "settled_carryover") and e.get("up_won") is not None}
    for mrow in m_live_period.iter_rows(named=True):
        up_won_map.setdefault(mrow["slug"], bool(mrow["up_won"]))

    traded_slugs = sorted({f["slug"] for f in makers if f["slug"] in up_won_map})
    print(f"  Our 39 live traded windows ({len(traded_slugs)} settled): up_won=True in {sum(1 for s in traded_slugs if up_won_map[s])}/{len(traded_slugs)} ({sum(1 for s in traded_slugs if up_won_map[s])/len(traded_slugs):.3f})")

    # Check px >= 0.70 and px <= 0.30 window outcomes in live fills
    px_hi = sorted({f["slug"] for f in makers if f["price"] >= 0.70 - 1e-9})
    px_lo = sorted({f["slug"] for f in makers if f["price"] <= 0.30 + 1e-9})
    hi_up = sum(1 for s in px_hi if up_won_map.get(s))
    lo_up = sum(1 for s in px_lo if up_won_map.get(s))
    print(f"  Live windows with fill px >= 0.70: {hi_up}/{len(px_hi)} up_won=True (mean fill px = {np.mean([f['price'] for f in makers if f['price']>=0.70-1e-9]):.3f})")
    print(f"  Live windows with fill px <= 0.30: {lo_up}/{len(px_lo)} up_won=True (mean fill px = {np.mean([f['price'] for f in makers if f['price']<=0.30+1e-9]):.3f})")

    # Check T&S calibration specifically during Dec 7 15:30 - 24:00 UTC (where TNS exists for live period)
    tns_live_span = pri.filter(pl.col("ws") >= t_live_start)
    if tns_live_span.height > 0:
        eval_cluster_edge(tns_live_span.filter((pl.col("t_left") > 60) & (pl.col("p") <= 0.30)).with_columns(num=pl.col("up_minus_p"), den=pl.lit(1.0)), "up_minus_p", "Dec7 15:30-24:00z Low [0.10,0.30] (>60s)", extra_cols=True)
        eval_cluster_edge(tns_live_span.filter((pl.col("t_left") > 60) & (pl.col("p") >= 0.70)).with_columns(num=pl.col("up_minus_p"), den=pl.lit(1.0)), "up_minus_p", "Dec7 15:30-24:00z High [0.70,0.90] (>60s)", extra_cols=True)


if __name__ == "__main__":
    main()
