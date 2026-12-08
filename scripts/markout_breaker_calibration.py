"""Calibrate the markout breaker of the live app from market data (research only).

The breaker (strategy/live/risk.py, Risk.on_markout) averages the 5 s markout of the last N maker
fills and pauses quoting for `markout_pause_s` when the average is below `markout_breaker_c`. This
script asks how long market maker markouts stay worse than normal after such a trip, and what
each pause length would cost. Nothing here trades or writes under data/.

Populations (per product):
  tns    Time & Sales fills (every fill, no side), side from census/us_sides.infer_sides: the
         matching retail print's side, else the quote rule. Tick-rule sides are dropped.
  exact  retail stream prints with the exact taker side. Each print is a fill with the maker
         on the other side.
One record per fill (unweighted); quantity-weighted means are reported beside them.

Eligible fill: the maker's fill whose OPEN book mid just before it is in the quoting band
(|mid - 0.5| in 0.2..0.4; 0.0..0.4 as a variant), more than 60 s before the window end, with OPEN
book mids (at most 2 s old) at +5 s and +30 s. Markout in cents per contract, the app's sign: a
maker buy (taker sold) is mid - price, a maker sell is price - mid.

Trigger on a subsample: our fills are a Bernoulli thinning of the population with p = rate *
period / population size, so the expected count is our live rate (fills per minute of open-window
time while the live app ran, from data/live_us/live) times the covered period. The rolling N-fill
average of their 5 s markouts is tested after each fill. A trip at T (the markout is known at fill
+ 5 s) pauses quoting from T for the pause length, clears the window, and skips population fills
in [T, T + pause).

Post-trip buckets use every population fill (not thinned) at T + [a, b) minutes. A trip is dropped
when its 60-minute post window touches a 5-minute slot with no eligible fills (closed market or no
data). Intervals are percentile intervals of a bootstrap over UTC hours (primary) and windows
(check); each replicate resamples clusters once for both the post-trip and the baseline means, so
their difference is paired.

Cross-check: an edge trigger when the rolling 5-minute mean of all population markouts drops below
the threshold (no thinning, no pause).

Pause cost: a pause of L after a trip gains -p * (sum of markouts of the population fills it
skips), in cents per contract. Converted to $ per covered hour at one contract per fill.

Writes reports/markout_breaker_calibration.json (one key per product) and prints a summary.

  uv run python scripts/markout_breaker_calibration.py [--products btc-5m,xrp-5m,eth-5m]
"""

from __future__ import annotations

import argparse
import json
import math
from collections import deque
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import polars as pl

from census.us_census import trading_days
from census.us_sides import infer_sides
from config import loader
from recorder import tns as tns_mod
from recorder.store import Store

ROOT = Path(__file__).resolve().parents[1]
WINDOW_S = 300
LATE_MS = 60_000
BOOK_MAX_AGE_MS = 2_000
SKEW_MAX_MS = 5_000
MARK_MS = 5_000
HOUR_MS = 3_600_000
BUCKETS = [(0, 2), (2, 5), (5, 10), (10, 15), (15, 30), (30, 60)]
PAUSES_MIN = [0, 2, 5, 10, 15, 30]
THRESHOLDS = [-0.5, -1.0, -2.0]
WINDOW_FILLS = [10, 20, 40]
APP_PAUSE_MIN = 15.0
PRIMARY_THR, PRIMARY_N = -1.0, 20
BANDS = {"in_band": (0.2, 0.4), "wide": (0.0, 0.4)}
DRAWS = 400
BOOT = 2000
SEED = 20261208
DEFAULT_START = "2026-12-06T17:00:00+00:00"
DEFAULT_END = "2026-12-08T03:00:00+00:00"
TRADE_COLS = ["slug", "trade_ms", "trade_ns", "trade_id", "price", "qty", "taker_side",
              "taker_buys_up", "maker_action", "taker_action"]


# ---------------------------------------------------------------- live fills (colour and rate)

def _jsonl(path: Path):
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:  # a line still being written
            continue


def live_rate(live: Path, open_ws: np.ndarray, tmax: float) -> dict:
    """Our maker fills per minute of OPEN market time while the live app ran.

    The population period counts 5-minute windows with OPEN books, and the app quotes only in
    those, so the rate uses the same clock: fills per minute of open windows that overlap a run,
    with both counts stopped at `tmax` (the last recorded window end). Wall-clock is reported too.
    """
    makers: dict[str, dict] = {}
    marks: dict[str, float] = {}
    spans: dict[str, list[float]] = {}
    breaker_lines = 0
    for f in sorted(live.glob("fills_*.jsonl")):
        for r in _jsonl(f):
            if r.get("kind") == "fill" and r.get("liquidity") == "maker":
                makers.setdefault(r["fid"], r)
            elif r.get("kind") == "mark" and str(r.get("h")) == "5":
                marks.setdefault(r["id"], float(r["cents"]))
    for f in sorted(live.glob("events_*.jsonl")):
        breaker_lines += sum(1 for line in f.read_text().splitlines()
                             if "markout breaker" in line)
        for r in _jsonl(f):
            if "run" in r and "t" in r:
                spans.setdefault(r["run"], []).append(float(r["t"]))
    wall = sum((max(v) - min(v)) / 60 for v in spans.values())
    open_min = 0.0
    for v in spans.values():
        t0, t1 = min(v), min(max(v), tmax)
        if t1 <= t0:
            continue
        lo = np.maximum(open_ws, t0)
        hi = np.minimum(open_ws + WINDOW_S, t1)
        open_min += float(np.clip(hi - lo, 0, None).sum()) / 60
    n_in = sum(1 for r in makers.values() if float(r["t"]) <= tmax)
    m5 = [marks[k] for k in makers if k in marks]
    return {
        "maker_fills": len(makers), "maker_fills_before_tmax": n_in, "runs": len(spans),
        "run_minutes_wall_clock": wall, "per_wall_min": len(makers) / wall,
        "open_window_minutes": open_min, "per_open_min": n_in / open_min,
        "markout5_mean_c": float(np.mean(m5)) if m5 else None, "markout5_n": len(m5),
        "breaker_event_lines": breaker_lines,
    }


# ---------------------------------------------------------------- loading

def load_books(root: Path, product: str) -> tuple[pl.DataFrame, pl.DataFrame, dict]:
    raw = Store(root, product, venue="us").scan("books").select(
        "slug", "window_start", "server_ms", "recv_ms", "state", "best_bid", "best_ask").collect()
    windows = raw.group_by("slug").agg(pl.col("window_start").first())
    skew = (pl.col("server_ms") - pl.col("recv_ms")).abs()
    openb = raw.filter(pl.col("state") == "MARKET_STATE_OPEN",
                       pl.col("best_bid").is_not_null(), pl.col("best_ask").is_not_null(),
                       pl.col("best_bid") < pl.col("best_ask"), pl.col("server_ms").is_not_null())
    n_open = openb.height
    openb = openb.filter(skew <= SKEW_MAX_MS).with_columns(
        mid=(pl.col("best_bid") + pl.col("best_ask")) / 2
    ).select("slug", "server_ms", "best_bid", "best_ask", "mid").sort("server_ms")
    stats = {"book_rows": raw.height, "open_rows": n_open,
             "open_dropped_clock_skew": n_open - openb.height}
    return windows, openb, stats


def load_books_windows(root: Path, product: str) -> pl.DataFrame:
    raw = Store(root, product, venue="us").scan("books").select("slug", "window_start").collect()
    return raw.unique("slug")


def load_trades(root: Path, product: str) -> tuple[pl.DataFrame, dict]:
    lf = Store(root, product, venue="us").scan("trades")
    have = lf.collect_schema().names()
    df = lf.select([c for c in TRADE_COLS if c in have]).collect()
    for c in TRADE_COLS:
        if c not in df.columns:
            df = df.with_columns(pl.lit(None).alias(c))
    df = df.with_columns(
        taker_buys_up=pl.coalesce(
            pl.col("taker_buys_up").cast(pl.Boolean),
            pl.when(pl.col("taker_side") == "ORDER_SIDE_BUY").then(True)
            .when(pl.col("taker_side") == "ORDER_SIDE_SELL").then(False)),
        trade_ms=pl.col("trade_ms").cast(pl.Int64),
        trade_ns=pl.col("trade_ns").cast(pl.Int64),
    ).filter(pl.col("trade_ms").is_not_null() & pl.col("taker_buys_up").is_not_null())
    n_raw = df.height
    has_id = pl.col("trade_id").is_not_null()
    by_id = df.filter(has_id).unique(subset=["trade_id"], keep="first", maintain_order=True)
    no_id = df.filter(~has_id).unique(maintain_order=True)   # exact repeats, old files only
    df = pl.concat([by_id, no_id])
    stats = {"prints_raw": n_raw, "prints_duplicates_dropped": n_raw - df.height,
             "prints": df.height}
    return df, stats


def tns_fills(tns: pl.DataFrame, trades: pl.DataFrame, openb: pl.DataFrame
              ) -> tuple[pl.DataFrame, dict]:
    sided = infer_sides(tns.select("ts_ns", "slug", "price", "qty", "seq"), trades,
                        openb.select("slug", "server_ms", "best_bid", "best_ask"))
    mix = {k: int(v) for k, v in sided.with_columns(pl.col("side_source").fill_null("none"))
           .group_by("side_source").len().iter_rows()}
    stats = {"tns_rows": tns.height, "side_source_rows": mix}
    f = sided.filter(pl.col("side_source").is_in(["stream", "quote"])).select(
        "slug", t_ms=pl.col("ts_ns") // 1_000_000, price="price", qty="qty",
        taker_buys_up="taker_buys_up", side_source="side_source")
    return f, stats


def exact_fills(trades: pl.DataFrame) -> pl.DataFrame:
    return trades.select("slug", t_ms=pl.col("trade_ms"), price="price", qty="qty",
                         taker_buys_up="taker_buys_up", side_source=pl.lit("exact"))


def attach(df: pl.DataFrame, openb: pl.DataFrame, at: str, out: str, strict: bool) -> pl.DataFrame:
    """Latest OPEN mid at or before df[at] (strictly before when `strict`), at most
    BOOK_MAX_AGE_MS old. A null mid when there is none."""
    k = openb.select("slug", (pl.col("server_ms") + int(strict)).alias("_k"),
                     pl.col("mid").alias(out)).sort("_k")
    res = df.sort(at).join_asof(k, left_on=at, right_on="_k", by="slug", strategy="backward",
                                check_sortedness=False)
    fresh = (pl.col(at) - pl.col("_k")) <= BOOK_MAX_AGE_MS
    return res.with_columns(pl.when(fresh).then(pl.col(out)).otherwise(None).alias(out)
                            ).drop("_k")


def assemble(fills: pl.DataFrame, windows: pl.DataFrame, openb: pl.DataFrame
             ) -> tuple[pl.DataFrame, dict]:
    """Eligible maker fills with markouts (cents per contract) and the band flag."""
    st = {"fills_in": fills.height}
    f = fills.join(windows, on="slug", how="inner")
    st["in_book_windows"] = f.height
    f = f.with_columns(window_end=pl.col("window_start") + WINDOW_S)
    f = f.filter(pl.col("t_ms") >= pl.col("window_start") * 1000,
                 pl.col("t_ms") < pl.col("window_end") * 1000 - LATE_MS)
    st["after_late_cut"] = f.height
    f = attach(f, openb, "t_ms", "mid_pre", strict=True).filter(pl.col("mid_pre").is_not_null())
    st["with_mid_before"] = f.height
    dist = (pl.col("mid_pre") - 0.5).abs()
    f = f.filter(dist <= 0.4 + 1e-9).with_columns(in_band=dist >= 0.2 - 1e-9)
    st["in_wide_band"] = f.height
    f = f.with_columns(t5=pl.col("t_ms") + MARK_MS, t30=pl.col("t_ms") + 30_000)
    f = attach(f, openb, "t5", "mid5", strict=False)
    f = attach(f, openb, "t30", "mid30", strict=False)
    buy = ~pl.col("taker_buys_up")
    f = f.with_columns(
        m5=pl.when(buy).then(pl.col("mid5") - pl.col("price"))
        .otherwise(pl.col("price") - pl.col("mid5")) * 100,
        m30=pl.when(buy).then(pl.col("mid30") - pl.col("price"))
        .otherwise(pl.col("price") - pl.col("mid30")) * 100,
    ).filter(pl.col("m5").is_not_null())
    st["with_mid_5s"] = f.height
    st["side_source"] = {k: int(v) for k, v in
                         f.group_by("side_source").len().iter_rows()}
    st["in_band_rows"] = int(f["in_band"].sum())
    return f.sort("t_ms"), st


# ---------------------------------------------------------------- populations and triggers

@dataclass
class Pop:
    t: np.ndarray        # fill time, ms, sorted
    m5: np.ndarray       # 5 s markout, cents per contract
    m30: np.ndarray      # 30 s markout (nan where missing)
    qty: np.ndarray
    hour: np.ndarray     # cluster index (UTC hour)
    win: np.ndarray      # cluster index (window)
    n_hours: int
    n_wins: int


def make_pop(df: pl.DataFrame) -> Pop:
    t = df["t_ms"].to_numpy().astype(np.int64)
    _, hour = np.unique(t // HOUR_MS, return_inverse=True)
    _, win = np.unique(df["window_start"].to_numpy(), return_inverse=True)
    return Pop(t=t, m5=df["m5"].to_numpy().astype(float), m30=df["m30"].to_numpy().astype(float),
               qty=df["qty"].to_numpy().astype(float), hour=hour.ravel(), win=win.ravel(),
               n_hours=int(hour.max()) + 1 if len(t) else 0,
               n_wins=int(win.max()) + 1 if len(t) else 0)


def sample_triggers(pop: Pop, rate: float, period_min: float, thr: float, n_fills: int,
                    pause_min: float, draws: int = DRAWS, seed: int = SEED) -> list[np.ndarray]:
    """Trip times (ms) per draw: the app's rule on a Bernoulli subsample of the population."""
    n = len(pop.t)
    p = min(1.0, rate * period_min / n)
    rng = np.random.default_rng(seed)
    t_list, m_list = pop.t.tolist(), pop.m5.tolist()
    pause_ms = int(round(pause_min * 60_000))
    out = []
    for _ in range(draws):
        k = int(rng.binomial(n, p))
        idx = np.sort(rng.choice(n, size=k, replace=False)).tolist()
        trips: list[int] = []
        win: deque[float] = deque()
        tot = 0.0
        p_from = p_until = -1
        for i in idx:
            t = t_list[i]
            if p_from <= t < p_until:          # quoting paused: this fill is not ours
                continue
            x = m_list[i]
            win.append(x)
            tot += x
            if len(win) > n_fills:
                tot -= win.popleft()
            if len(win) == n_fills and tot / n_fills < thr:
                T = t + MARK_MS                 # the markout is known 5 s after the fill
                trips.append(T)
                if pause_ms > 0:
                    p_from, p_until = T, T + pause_ms
                win.clear()
                tot = 0.0
        out.append(np.asarray(trips, dtype=np.int64))
    return out


def direct_triggers(pop: Pop, thr: float, span_ms: int = 300_000, min_n: int = 30) -> np.ndarray:
    """Edge triggers on the rolling 5-minute mean of all population markouts (no thinning)."""
    known = pop.t + MARK_MS
    cs = np.concatenate([[0.0], np.cumsum(pop.m5)])
    j = np.arange(len(known))
    lo = np.searchsorted(known, known - span_ms, side="right")
    cnt = j + 1 - lo
    avg = np.where(cnt >= min_n, (cs[j + 1] - cs[lo]) / np.maximum(cnt, 1), np.nan)
    below = avg < thr
    edge = below & ~np.concatenate([[False], below[:-1]])
    return known[edge]


def covered_slots(windows_ws: np.ndarray) -> tuple[np.ndarray, np.ndarray, int]:
    """5-minute slots from the first to the last population window; covered = has fills."""
    base = int(windows_ws.min())
    grid = np.arange(base, int(windows_ws.max()) + WINDOW_S, WINDOW_S)
    cov = np.isin(grid, windows_ws)
    return grid, cov, base


def valid_trips(trips: np.ndarray, cov: np.ndarray, base: int) -> np.ndarray:
    """Trips whose 60 minutes after them are all covered slots."""
    if trips.size == 0:
        return trips
    unc = np.concatenate([[0], np.cumsum(~cov)])
    s0 = (trips // 1000 - base) // WINDOW_S
    s1 = (trips // 1000 + 3600 - base) // WINDOW_S
    ok = (s0 >= 0) & (s1 < len(cov))
    s0c, s1c = np.clip(s0, 0, len(cov) - 1), np.clip(s1, 0, len(cov) - 1)
    ok &= (unc[s1c + 1] - unc[s0c]) == 0
    return trips[ok]


# ---------------------------------------------------------------- statistics

def bincount(x: np.ndarray, w: np.ndarray, k: int) -> np.ndarray:
    return np.bincount(x, weights=w, minlength=k).astype(float)


def multiplicity(lo: np.ndarray, hi: np.ndarray, n: int) -> np.ndarray:
    c = np.zeros(n + 1, dtype=np.int64)
    np.add.at(c, lo, 1)
    np.add.at(c, hi, -1)
    return np.cumsum(c)[:n].astype(float)


def boot_weights(k: int, rng: np.random.Generator) -> np.ndarray:
    idx = rng.integers(0, k, size=(BOOT, k))
    w = np.zeros((BOOT, k))
    np.add.at(w, (np.arange(BOOT)[:, None], idx), 1.0)
    return w


def pct(x: np.ndarray) -> list[float | None]:
    x = x[~np.isnan(x)]
    if x.size == 0:
        return [None, None]
    return [float(np.percentile(x, 2.5)), float(np.percentile(x, 97.5))]


def _ratio(s: float, n: float) -> float:
    return float(s / n) if n > 0 else float("nan")


def bucket_table(pop: Pop, vals: np.ndarray, trips: np.ndarray, boots: dict) -> list[dict]:
    """Markout in each post-trip bucket against the unconditional mean of the population."""
    n = len(pop.t)
    valid = ~np.isnan(vals)
    v = np.where(valid, vals, 0.0)
    c = valid.astype(float)
    q = pop.qty
    base = {"hour": (pop.hour, pop.n_hours), "window": (pop.win, pop.n_wins)}
    sums = {}
    for key, (cl, k) in base.items():
        sums[key] = {
            "b": (bincount(cl, v, k), bincount(cl, c, k)),
            "bq": (bincount(cl, v * q, k), bincount(cl, c * q, k)),
        }
    out = []
    with np.errstate(divide="ignore", invalid="ignore"):
        for a, b in BUCKETS:
            lo = np.searchsorted(pop.t, trips + a * 60_000, side="left")
            hi = np.searchsorted(pop.t, trips + b * 60_000, side="left")
            mu = multiplicity(lo, hi, n)
            row = {"from_min": a, "to_min": b, "n_trip_draws": int(len(trips)),
                   "n_pairs": float((mu * c).sum()), "n_fills": int(((mu > 0) & valid).sum())}
            for key, (cl, k) in base.items():
                Sb, Nb = sums[key]["b"]
                Sbq, Nbq = sums[key]["bq"]
                Sp = bincount(cl, mu * v, k)
                Np = bincount(cl, mu * c, k)
                Spq = bincount(cl, mu * v * q, k)
                Npq = bincount(cl, mu * c * q, k)
                W = boots[key]
                post, bas = _ratio(Sp.sum(), Np.sum()), _ratio(Sb.sum(), Nb.sum())
                pb = (W @ Sp) / (W @ Np)
                bb = (W @ Sb) / (W @ Nb)
                db = pb - bb
                qpost, qbas = _ratio(Spq.sum(), Npq.sum()), _ratio(Sbq.sum(), Nbq.sum())
                qdb = (W @ Spq) / (W @ Npq) - (W @ Sbq) / (W @ Nbq)
                if key == "hour":
                    row.update(post_c=post, post_ci_hour=pct(pb), base_c=bas,
                               base_ci_hour=pct(bb), diff_c=post - bas, diff_ci_hour=pct(db),
                               qty_post_c=qpost, qty_base_c=qbas,
                               qty_diff_c=qpost - qbas, qty_diff_ci_hour=pct(qdb))
                else:
                    row.update(diff_ci_window=pct(db))
            out.append(row)
    return out


def hour_boots(pop: Pop, rng: np.random.Generator) -> dict:
    return {"hour": boot_weights(pop.n_hours, rng), "window": boot_weights(pop.n_wins, rng)}


def pause_cost(pop: Pop, rate: float, period_min: float, pause_min: float, p: float,
               hours: float, W: np.ndarray, draws: int = DRAWS) -> dict:
    trips_all = sample_triggers(pop, rate, period_min, PRIMARY_THR, PRIMARY_N, pause_min, draws)
    n = len(pop.t)
    L = int(round(pause_min * 60_000))
    f = np.zeros(n)
    union_ms = 0.0
    n_trips = 0
    for T in trips_all:
        n_trips += len(T)
        if pause_min == 0 or len(T) == 0:
            continue
        lo = np.searchsorted(pop.t, T, side="left")
        hi = np.searchsorted(pop.t, T + L, side="left")
        f += (multiplicity(lo, hi, n) > 0)
        gaps = np.minimum(L, np.diff(T)) if len(T) > 1 else np.zeros(0)
        union_ms += float(gaps.sum() + L)
    f /= draws
    m = pop.m5
    V = -p * f * m                                  # cents per contract, expected, per fill
    Vh = bincount(pop.hour, V, pop.n_hours)
    value_c_h = float(Vh.sum() / hours) if hours > 0 else float("nan")
    boot_c = (W @ Vh) / hours
    paused = f.sum()
    paused_q = (f * pop.qty).sum()
    return {
        "pause_min": pause_min,
        "triggers_per_h": (n_trips / draws) / hours,
        "paused_time_share": union_ms / draws / (period_min * 60_000) if pause_min else 0.0,
        "paused_fills_mean_c": float((f * m).sum() / paused) if paused > 0 else None,
        "kept_fills_mean_c": float(((1 - f) * m).sum() / (1 - f).sum()),
        "gain_c_per_h": value_c_h,
        "gain_usd_per_h": value_c_h * 0.01,              # one contract per fill
        "gain_usd_per_h_ci": [None if x is None else x * 0.01 for x in pct(boot_c)],
        "paused_fills_mean_c_per_contract": float((f * m * pop.qty).sum() / paused_q)
        if paused_q > 0 else None,
        "kept_fills_mean_c_per_contract": float(((1 - f) * m * pop.qty).sum()
                                                / ((1 - f) * pop.qty).sum()),
    }


# ---------------------------------------------------------------- one product

def run_product(product: str, data_root: Path, live: Path, start: int, end: int,
                draws: int, rate_live: dict, boot_seed: int) -> dict:
    print(f"== {product}")
    windows, openb, book_stats = load_books(data_root, product)
    trades, trade_stats = load_trades(data_root, product)
    days = trading_days(start, end)
    tns = tns_mod.load(data_root, product, days[0], days[-1]).join(
        windows.select("slug"), on="slug", how="semi")
    f_tns, side_stats = tns_fills(tns, trades, openb)
    f_ex = exact_fills(trades.join(windows.select("slug"), on="slug", how="semi"))
    out: dict = {"books": book_stats, "prints": trade_stats, "tns": side_stats,
                 "rate": rate_live, "sources": {}}
    rng = np.random.default_rng(boot_seed)
    rate = rate_live["per_open_min"]
    for src, f in (("tns", f_tns), ("exact", f_ex)):
        elig, st = assemble(f, windows, openb)
        ws = elig["window_start"].unique().to_numpy()
        grid, cov, base = covered_slots(ws)
        period_min = float(cov.sum() * WINDOW_S / 60)
        hours = period_min / 60
        print(f"  {src}: eligible(wide) {elig.height:,}, covered windows {int(cov.sum())}, "
              f"period {hours:.2f} h, last fill "
              f"{datetime.fromtimestamp(int(elig['t_ms'].max()) / 1000, UTC).isoformat()}")
        sec: dict = {"assembly": st, "covered_windows": int(cov.sum()),
                     "slots": int(len(cov)), "period_h": hours, "bands": {}}
        for band in BANDS:
            df = elig.filter(pl.col("in_band")) if band == "in_band" else elig
            if df.is_empty():
                continue
            pop = make_pop(df)
            boots = hour_boots(pop, rng)
            Wh = boots["hour"]
            p = rate * period_min / len(pop.t)     # thinning: expected our fills = rate * period
            Sb = bincount(pop.hour, pop.m5, pop.n_hours)
            Nb = bincount(pop.hour, np.ones(len(pop.t)), pop.n_hours)
            pop_stats = {
                "n": int(len(pop.t)), "mean5_c": float(pop.m5.mean()),
                "median5_c": float(np.median(pop.m5)), "sd5_c": float(pop.m5.std()),
                "mean30_c": float(np.nanmean(pop.m30)),
                "mean5_by_side": {k: float(v) for k, v in df.group_by("side_source").agg(
                    pl.col("m5").mean()).iter_rows()},
                "mean5_ci_hour": pct((Wh @ Sb) / (Wh @ Nb)),
                "share_buy_maker": float(1 - df["taker_buys_up"].mean()),
                "p_thin": p, "fills_per_h": len(pop.t) / hours,
                "hour_clusters": pop.n_hours, "window_clusters": pop.n_wins,
                "side_source": st["side_source"] if band == "wide" else None,
            }
            raw = np.concatenate(sample_triggers(
                pop, rate, period_min, PRIMARY_THR, PRIMARY_N, APP_PAUSE_MIN, draws))
            tr = valid_trips(raw, cov, base)
            prim = {
                "trips_per_h": len(raw) / draws / hours,
                "trips_per_h_valid": len(tr) / draws / hours,
                "buckets_5s": bucket_table(pop, pop.m5, tr, boots),
                "buckets_30s": bucket_table(pop, pop.m30, tr, boots),
            }
            # direct cross-check: no thinning, no pause, edge trigger on the 5-minute mean
            cross = {}
            for thr in THRESHOLDS:
                raw_d = direct_triggers(pop, thr)
                dt_ = valid_trips(raw_d, cov, base)
                cross[str(thr)] = {"trips": int(len(raw_d)), "trips_per_h": len(raw_d) / hours,
                                   "buckets_5s": bucket_table(pop, pop.m5, dt_, boots)}
            # pause cost at the app's trigger
            costs = []
            for L in PAUSES_MIN:
                costs.append(pause_cost(pop, rate, period_min, float(L), p, hours, Wh, draws))
            # sensitivity: thresholds x windows at the app's pause
            sens = []
            for thr in THRESHOLDS:
                for nf in WINDOW_FILLS:
                    raw = sample_triggers(pop, rate, period_min, thr, nf, APP_PAUSE_MIN, draws)
                    tr_s = valid_trips(np.concatenate(raw), cov, base)
                    sens.append({"thr_c": thr, "window_fills": nf,
                                 "trips_per_h": sum(len(x) for x in raw) / draws / hours,
                                 "buckets_5s": bucket_table(pop, pop.m5, tr_s, boots)})
            # live-rate sensitivity: half the measured rate (one fill per two minutes)
            half = sample_triggers(pop, rate * 0.5, period_min, PRIMARY_THR, PRIMARY_N,
                                   APP_PAUSE_MIN, draws)
            tr_h = valid_trips(np.concatenate(half), cov, base)
            sens.append({"thr_c": PRIMARY_THR, "window_fills": PRIMARY_N,
                         "rate_per_min": rate * 0.5,
                         "trips_per_h": sum(len(x) for x in half) / draws / hours,
                         "buckets_5s": bucket_table(pop, pop.m5, tr_h, boots)})
            sec["bands"][band] = {"population": pop_stats, "primary": prim,
                                  "crosscheck": cross, "pause_cost": costs,
                                  "sensitivity": sens}
            print_band(src, band, pop_stats, prim, costs, cross)
        out["sources"][src] = sec
    return out


def print_band(src, band, pop_stats, prim, costs, cross) -> None:
    b = pop_stats
    lo, hi = b["mean5_ci_hour"]
    print(f"  [{src} {band}] n {b['n']:,} ({b['fills_per_h']:.0f}/h), mean5 "
          f"{b['mean5_c']:+.2f}c [{lo:+.2f}, {hi:+.2f}], sd {b['sd5_c']:.1f}c, "
          f"p {b['p_thin']:.4f}, by side {b['mean5_by_side']}")
    print(f"    trips/h per draw {prim['trips_per_h']:.2f} (after coverage filter "
          f"{prim['trips_per_h_valid']:.2f}); post-trip diff (5 s, c, hour CI):")
    for r in prim["buckets_5s"]:
        ci = r["diff_ci_hour"]
        print(f"      {r['from_min']:>2}-{r['to_min']:<2} min  n {r['n_fills']:>6,}  "
              f"post {r['post_c']:+.2f}  diff {r['diff_c']:+.2f} "
              f"[{ci[0]:+.2f}, {ci[1]:+.2f}]  trip-draws {r['n_trip_draws']}")
    for c in costs:
        if c["pause_min"] == 0:
            continue
        g = c["gain_usd_per_h_ci"]
        print(f"    pause {c['pause_min']:>4.0f} min: share {c['paused_time_share']:.3f}, "
              f"gain ${c['gain_usd_per_h']:+.4f}/h [{g[0]:+.4f}, {g[1]:+.4f}]")
    for k, v in cross.items():
        print(f"    direct {k}c: {v['trips']} edge trips ({v['trips_per_h']:.2f}/h)")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--products", default="btc-5m")
    ap.add_argument("--start", default=DEFAULT_START)
    ap.add_argument("--end", default=DEFAULT_END)
    ap.add_argument("--draws", type=int, default=DRAWS)
    ap.add_argument("--json", default=str(ROOT / "reports" / "markout_breaker_calibration.json"))
    a = ap.parse_args()
    live_cfg = loader.load("live_us")
    data_root = ROOT / live_cfg["record"]["data_root"]
    live = ROOT / live_cfg["data_root"] / "live"
    start = int(datetime.fromisoformat(a.start).timestamp())
    end = int(datetime.fromisoformat(a.end).timestamp())
    _, b_open, _ = load_books(data_root, "btc-5m")
    open_ws = np.unique(b_open.join(load_books_windows(data_root, "btc-5m"), on="slug")
                        ["window_start"].to_numpy()).astype(float)
    tmax = float(open_ws.max() + WINDOW_S)
    rate = live_rate(live, open_ws, tmax)
    print(f"live: {rate['maker_fills_before_tmax']} maker fills in "
          f"{rate['open_window_minutes']:.1f} open-window minutes = "
          f"{rate['per_open_min']:.3f}/min (wall clock {rate['per_wall_min']:.3f}/min); "
          f"live 5 s markout {rate['markout5_mean_c']} c (n {rate['markout5_n']})")
    result = {"generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
              "params": {"window_s": WINDOW_S, "late_cut_s": LATE_MS / 1000,
                         "book_max_age_s": BOOK_MAX_AGE_MS / 1000,
                         "buckets_min": BUCKETS, "pauses_min": PAUSES_MIN,
                         "thresholds_c": THRESHOLDS, "window_fills": WINDOW_FILLS,
                         "primary": {"thr_c": PRIMARY_THR, "window_fills": PRIMARY_N,
                                     "app_pause_min": APP_PAUSE_MIN},
                         "bands": BANDS, "draws": a.draws, "bootstrap": BOOT, "seed": SEED,
                         "start": a.start, "end": a.end},
              "products": {}}
    for product in [p.strip() for p in a.products.split(",") if p.strip()]:
        result["products"][product] = run_product(
            product, data_root, live, start, end, a.draws, rate, SEED)
    path = Path(a.json)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(_clean(result), indent=1))
    print(f"JSON written to {path}")


def _clean(x):
    if isinstance(x, dict):
        return {str(k): _clean(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_clean(v) for v in x]
    if isinstance(x, (np.integer,)):
        return int(x)
    if isinstance(x, (np.floating, float)):
        return None if math.isnan(float(x)) else float(x)
    return x


if __name__ == "__main__":
    main()
