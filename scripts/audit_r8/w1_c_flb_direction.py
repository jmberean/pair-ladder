"""W1-c: Is the favourite/longshot settlement P&L just direction? (BTC 5m, Polymarket US)

Read-only on data/. Prints the numbers it quotes. Run:
    uv run python scripts/audit_r8/w1_c_flb_direction.py

Design
- Settled windows: data/us/btc-5m/markets (up_won). Price path: Time & Sales last print
  within 10 s, on a 5 s grid from 60 s to 240 s before close (the live quoting range).
  T&S exists for Nov 22 to Dec 7 only (16 days); Dec 8 has books, not T&S.
- Direction-neutral FLB statistic per snapshot: resid = up - p. Favourite points p in
  [0.70, 0.90], longshot points p in [0.10, 0.30]. Per day D_d = mean(resid | fav) -
  mean(resid | long). A common directional drift shifts both residuals the same way and
  cancels in D; a real favourite-longshot bias does not. D > 0 is the FLB direction.
- Calibration for the live check: E[up | Up-price decile, t_left bin] estimated on days
  before Dec 7 only (out of sample for the live fills on Dec 7 and Dec 8). Expected
  per-contract settlement P&L of a fill = s * (E[up | bin] - price), s = +1 bid, -1 ask.
  Realised = s * (up_won - price), settled (held to close, flatten ignored).
- Intervals: window-clustered cluster-t (census.stats.cluster_t_ratio) and day-clustered
  cluster-t (16 or 17 days). Days are the unit for direction; windows for noise.
"""

from __future__ import annotations

import datetime as _dt
import glob
import json
import sys
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.stats import cluster_t_ratio  # noqa: E402

MARKETS = str(ROOT / "data" / "us" / "btc-5m" / "markets" / "date=*" / "*.parquet")
TNS = str(ROOT / "data" / "us" / "btc-5m" / "tns" / "date=*" / "*.parquet")
LIVE = ROOT / "data" / "live_us" / "live"
LIVE_DAY_START = 1796601600  # 2026-12-07 00:00 UTC: calibration uses windows before this


def ci_mean(num_w: np.ndarray, den_w: np.ndarray) -> tuple[float, float, float, int]:
    """Ratio sum(num)/sum(den) with a cluster-t interval (clusters = num_w entries)."""
    keep = den_w > 0
    num_w, den_w = num_w[keep], den_w[keep]
    if len(num_w) < 2:
        return float("nan"), float("nan"), float("nan"), len(num_w)
    th, lo, hi, _ = cluster_t_ratio(num_w, den_w)
    return float(th), float(lo), float(hi), len(num_w)


def fmt(th, lo, hi, g, scale=100.0, unit="c"):
    return f"{th*scale:+7.2f}{unit} [{lo*scale:+7.2f}, {hi*scale:+7.2f}] G={g}"


def load_markets() -> pl.DataFrame:
    df = pl.concat([pl.read_parquet(f).select("slug", "window_start", "window_end", "up_won")
                    for f in sorted(glob.glob(MARKETS))], how="diagonal_relaxed")
    return (
        df.unique("slug", keep="first")
        .filter(pl.col("up_won").is_not_null())
        .with_columns(ws=pl.col("window_start").cast(pl.Int64), we=pl.col("window_end").cast(pl.Int64),
                      up=pl.col("up_won").cast(pl.Float64))
        .sort("ws")
    )


def build_grid(mk: pl.DataFrame):
    tns = pl.concat([pl.read_parquet(f).select("ts_ns", "slug", "price") for f in sorted(glob.glob(TNS))],
                    how="diagonal_relaxed").with_columns(t=pl.col("ts_ns").cast(pl.Float64) / 1e9).sort(["slug", "t"])
    pm = {}
    for (slug,), g in tns.group_by(["slug"], maintain_order=True):
        pm[slug] = (g["t"].to_numpy(), g["price"].to_numpy())
    rows = []
    for r in mk.iter_rows(named=True):
        if r["slug"] not in pm:
            continue
        ts, ps = pm[r["slug"]]
        ws, we, up = r["ws"], r["we"], r["up"]
        grid = np.arange(ws + 60, we - 60 + 1, 5, dtype=float)  # t_left 240..60 s
        if grid.size == 0:
            continue
        idx = np.searchsorted(ts, grid, side="right") - 1
        ok = (idx >= 0) & ((grid - ts[np.maximum(idx, 0)]) <= 10.0)
        for g_t, p in zip(grid[ok], ps[idx[ok]]):
            rows.append((r["slug"], ws, we - g_t, float(p), up))
    df = pl.DataFrame(rows, schema=["slug", "ws", "t_left", "p", "up"], orient="row")
    day = (pl.col("ws") // 86400).cast(pl.Int64)
    return df.with_columns(day=day, resid=pl.col("up") - pl.col("p"))


def live_fills() -> list[dict]:
    out = []
    for f in sorted(glob.glob(str(LIVE / "fills_*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            if not line.strip():
                continue
            r = json.loads(line)
            if r.get("kind") == "fill" and not r.get("exit") and not r.get("ghost") and r.get("t_src") != "ghost":
                out.append(r)
    return out


def main() -> None:
    mk = load_markets()
    print(f"settled BTC 5m windows (markets): {mk.height}; days {(mk['ws'] // 86400).n_unique()}")
    g = build_grid(mk)
    print(f"grid snapshots with T&S price: {g.height} across {g['slug'].n_unique()} windows, "
          f"{g['day'].n_unique()} days (t_left 60..240 s)")

    # 1. Direction-neutral favourite minus longshot residual, by day
    band = g.filter(((pl.col("p") >= 0.70) & (pl.col("p") <= 0.90)) | ((pl.col("p") >= 0.10) & (pl.col("p") <= 0.30)))
    band = band.with_columns(fav=(pl.col("p") >= 0.5))
    print("\n=== 1. FAV minus LONG residual (up - p), direction-neutral, per day ===")
    print(f"{'day':>12} {'n_snap':>7} {'G':>4} {'up_rate':>8} {'mean_p':>7} {'fav_res':>8} {'long_res':>9} {'D=fav-long':>11}")
    day_rows = []
    for d, sub in band.group_by("day", maintain_order=True):
        dd = d[0] if isinstance(d, tuple) else d
        f = sub.filter(pl.col("fav"))["resid"]
        lg = sub.filter(~pl.col("fav"))["resid"]
        if f.len() == 0 or lg.len() == 0:
            continue
        day_rows.append((dd, sub.height, sub["slug"].n_unique(), sub["up"].mean(), sub["p"].mean(),
                         f.mean(), lg.mean(), f.mean() - lg.mean()))
    day_rows.sort()
    for dd, n, G, ur, mp, fr, lr, D in day_rows:
        lab = _dt.datetime.fromtimestamp(dd * 86400, _dt.UTC).strftime("%Y-%m-%d")
        print(f"{lab:>12} {n:>7} {G:>4} {ur:>8.3f} {mp:>7.3f} {fr*100:>+7.2f}c {lr*100:>+8.2f}c {D*100:>+10.2f}c")
    # pooled with window clustering and day clustering
    pw = band.group_by("slug").agg(
        pl.col("resid").filter(pl.col("fav")).sum().alias("sf"), pl.col("fav").sum().alias("nf"),
        pl.col("resid").filter(~pl.col("fav")).sum().alias("sl"), (~pl.col("fav")).sum().alias("nl"),
        pl.col("day").first())
    # Linearised: per window contribution to D = sf/nf - sl/nl, weight by windows: use stacked estimator
    dayg = pw.group_by("day").agg(pl.col("sf").sum(), pl.col("nf").sum(), pl.col("sl").sum(), pl.col("nl").sum())
    D_days = (dayg["sf"] / dayg["nf"] - dayg["sl"] / dayg["nl"]).to_numpy()
    # day-clustered cluster-t on the mean of day-level D (equal weight per day)
    tD, loD, hiD, gD = ci_mean(D_days, np.ones_like(D_days))
    print(f"\n  Pooled D, equal weight per day: {fmt(tD, loD, hiD, gD)} (days={gD}); "
          f"days with D>0: {int((D_days>0).sum())}/{gD}")
    # window-clustered, snapshot-weighted: stack fav and long residual sums per window
    wsum = pw.with_columns(
        fav_mean=pl.col("sf") / pl.col("nf").cast(pl.Float64), long_mean=pl.col("sl") / pl.col("nl").cast(pl.Float64))
    wD = (wsum.filter(pl.col("nf") > 0).with_columns(
        d_w=pl.col("fav_mean")).sort("slug"))
    # Window-clustered: D = mean over fav points minus mean over long points, both pooled
    num = np.concatenate([pw["sf"].to_numpy(), -pw["sl"].to_numpy()])
    den = np.concatenate([pw["nf"].to_numpy(), pw["nl"].to_numpy()]).astype(float)
    # approximation: ratio of fav-sum to fav-n minus long-sum to long-n, computed via linearisation
    fav_num, fav_den = pw["sf"].to_numpy(), pw["nf"].to_numpy().astype(float)
    lg_num, lg_den = pw["sl"].to_numpy(), pw["nl"].to_numpy().astype(float)
    thf, lof, hif, Gf = ci_mean(fav_num, fav_den)
    thl, lol, hil, Gl = ci_mean(lg_num, lg_den)
    print(f"  fav residual (window-clustered): {fmt(thf, lof, hif, Gf)}")
    print(f"  long residual (window-clustered): {fmt(thl, lol, hil, Gl)}")
    print(f"  D = fav - long (point, window-clustered on each side): {(thf-thl)*100:+.2f}c")

    # 2. Calibration table from days before the live days (out of sample for Dec 7 and 8)
    print("\n=== 2. CALIBRATION E[up | Up-price bin, t_left bin] (windows before 2026-12-07) ===")
    cal = g.filter(pl.col("ws") < LIVE_DAY_START).with_columns(
        pbin=(pl.col("p") * 10).floor().clip(0, 9).cast(pl.Int32),
        tbin=pl.when(pl.col("t_left") < 120).then(0).when(pl.col("t_left") < 180).then(1).otherwise(2))
    ct = cal.group_by(["pbin", "tbin"]).agg(pl.col("up").mean().alias("eup"), pl.len().alias("n"),
                                              pl.col("slug").n_unique().alias("G"), pl.col("p").mean().alias("mp"))
    ct = ct.sort(["pbin", "tbin"])
    print(f"  {'p bin':>9} {'t_left':>9} {'n':>7} {'G':>5} {'mean p':>7} {'E[up]':>7} {'E[up]-p':>8}")
    for r in ct.iter_rows(named=True):
        lo_b = r["pbin"] / 10
        tl = ["60-120", "120-180", "180-240"][r["tbin"]]
        print(f"  {lo_b:>4.1f}-{lo_b+0.1:<4.1f} {tl:>9} {r['n']:>7} {r['G']:>5} {r['mp']:>7.3f} {r['eup']:>7.3f} {(r['eup']-r['mp'])*100:>+7.2f}c")
    cal_map = {(r["pbin"], r["tbin"]): r["eup"] for r in ct.iter_rows(named=True)}

    # 3. Live maker fills: realised settlement vs calibration-expected (fills on Dec 7 and 8)
    fills = live_fills()
    rows = []
    for f in fills:
        s = 1.0 if f["side"] == "bid" else -1.0
        price = float(f["price"])
        tl = float(f["t_to_close"])
        tbin = 0 if tl < 120 else (1 if tl < 180 else 2)
        pbin = min(int(price * 10), 9)
        # Up outcome from the market record
        slug = f["slug"]
        rows.append((f["run"], slug, int(f["window_start"]), s, price, pbin, tbin, tl))
    up = dict(zip(mk["slug"].to_list(), mk["up"].to_list()))
    # Windows settled after the market fetch: the run's own window_result rows (Dec 8 evening)
    for f in sorted(glob.glob(str(LIVE / "events_*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            e = json.loads(line) if line.strip() else {}
            if e.get("kind") in ("window_result", "settled_carryover") and e.get("slug") and e.get("up_won") is not None:
                up.setdefault(e["slug"], bool(e["up_won"]))
    out = []
    for run, slug, ws, s, price, pbin, tbin, tl in rows:
        if slug not in up:
            continue
        u = up[slug]
        realised = s * (u - price) * 100
        e = cal_map.get((pbin, tbin))
        if e is None:
            continue
        expected = s * (e - price) * 100
        out.append((slug, price, s, realised, expected, ws, tl, run))
    print("\n=== 3. LIVE MAKER FILLS: realised settle vs calibration-expected (out of sample) ===")
    print(f"  fills with a calibration cell: {len(out)} in {len({o[0] for o in out})} windows")
    def block(name, sel):
        if not sel:
            print(f"  {name:<28} none")
            return
        slugs = [o[0] for o in sel]
        real = np.array([o[3] for o in sel]); exp_ = np.array([o[4] for o in sel])
        wid = {sl: i for i, sl in enumerate(sorted(set(slugs)))}
        wi = np.array([wid[s] for s in slugs])
        for lab, arr in (("realised", real), ("expected", exp_), ("luck=real-exp", real - exp_)):
            num = np.bincount(wi, weights=arr, minlength=len(wid))
            den = np.bincount(wi, minlength=len(wid)).astype(float)
            th, lo, hi, G = ci_mean(num, den)
            # values are already in cents per contract (fills are 1 contract)
            print(f"  {name:<22} {lab:<15} n={len(sel):>3} {fmt(th, lo, hi, G, scale=1.0)}")
    block("all live fills", out)
    block("bid price < 0.30 (long)", [o for o in out if o[1] < 0.30 and o[2] > 0])
    block("ask price > 0.70 (long)", [o for o in out if o[1] > 0.70 and o[2] < 0])
    block("bid price > 0.70 (fav)", [o for o in out if o[1] > 0.70 and o[2] > 0])
    block("ask price < 0.30 (fav)", [o for o in out if o[1] < 0.30 and o[2] < 0])


if __name__ == "__main__":
    main()
