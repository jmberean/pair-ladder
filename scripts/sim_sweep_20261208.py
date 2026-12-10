# ruff: noqa: E501
"""Backtest sweep of the live BTC 5m config and variants on recorded US days (Dec 8 live A/A).

One process per (day, variant); results as JSON lines. Base = `config/live_us.toml [live]`
(A arm; `ab` dropped). The simulator has no trend guard, venue-jump pause or toxicity pause,
and fills come from recorded prints that miss part of the tape: compare variants with each
other, not with live dollars.

    nice -n 19 uv run python scripts/sim_sweep_20261208.py --days 2026-12-06,2026-12-07 \
        --out reports/sim_sweep_20261208.jsonl [--jobs 12] [--limit N]
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import time
import tomllib
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import replace
from pathlib import Path

import numpy as np
import polars as pl

from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window
from strategy.live.params import LiveParams
from strategy.live.risk import Risk

ROOT = Path(__file__).resolve().parents[1]


def base_params() -> LiveParams:
    cfg = tomllib.loads((ROOT / "config/live_us.toml").read_text())
    live = dict(cfg["live"])
    live.pop("ab", None)
    return LiveParams.from_config({"live": live})


VARIANTS: dict[str, tuple[dict, dict]] = {
    # name: (LiveParams overrides, BacktestConfig overrides)
    "live": ({}, {}),
    "ramp_off": ({"late_inv_start_s": 0.0, "late_gamma_mult": 1.0}, {}),
    "reduce_outside_band": ({}, {"reduce_outside_band": True}),
    "band_0.10_0.40": ({"min_abs_moneyness": 0.10}, {}),
    "band_0.20_0.45": ({"max_abs_moneyness": 0.45}, {}),
    "band_0.10_0.40_reduce": ({"min_abs_moneyness": 0.10}, {"reduce_outside_band": True}),
    "stop_30s": ({"stop_quoting_s": 30.0}, {}),
    "stop_90s": ({"stop_quoting_s": 90.0}, {}),
    "ramp_start_240": ({"late_inv_start_s": 240.0}, {}),
    "no_exit_mgr": ({}, {"use_exit_manager": False}),
}


MAX_GAP_S = 5
GAP_MARGIN_S = 600   # a window starting this close after a gap is skipped too (warm-up)


def proxy_rows() -> pl.DataFrame:
    """Every recorded proxy row (`brti_proxy_ws`). `avail_ms`, when the file has it, is when the
    row was computed; older files only have the scheduled `calc_ms`."""
    files = sorted((ROOT / "data/index/btc-usd/brti_proxy_ws").glob("date=*/*.parquet"))
    if not files:
        return pl.DataFrame(schema={"calc_ms": pl.Int64, "avail_ms": pl.Int64, "value": pl.Float64})
    frames = []
    for f in files:
        cols = ["calc_ms", "value"] + (["avail_ms"] if "avail_ms" in pl.read_parquet_schema(f)
                                       else [])
        frames.append(pl.read_parquet(f, columns=cols))
    return pl.concat(frames, how="diagonal_relaxed")


def extend_index(t0: int, x: np.ndarray, proxy: pl.DataFrame | None = None
                 ) -> tuple[int, np.ndarray, list[tuple[int, int]]]:
    """The cached settlement series (rebuilt 1 s prints) ends Dec 6 22:00 UTC. Extend it with
    our own streamed proxy (`brti_proxy_ws`, 0.3 bp sd vs real BRTI, the value the live app
    trades on).

    Audit #27: only VALID proxy values are grouped, so a run of failed (null, NaN) rows is a
    gap in the seconds, not a value carried forward. A second with no valid value is NaN in the
    returned array, which the simulator reads as a missing print (the feed goes stale and the
    window does not quote). Each value is published at the second its row became available
    (`avail_ms`, else `calc_ms`), so a late wakeup never shows a value early. Returns the
    gaps longer than MAX_GAP_S so windows overlapping them can be skipped (`gap_overlaps`)."""
    px = proxy_rows() if proxy is None else proxy
    end = t0 + len(x)
    stamp = (pl.coalesce("avail_ms", "calc_ms") if "avail_ms" in px.columns
             else pl.col("calc_ms"))
    ok = (px.filter(pl.col("value").is_not_null() & pl.col("value").is_finite()
                    & (pl.col("value") > 0))
          .with_columns(stamp_ms=stamp.cast(pl.Int64))
          .with_columns(s=-(-pl.col("stamp_ms") // 1000))     # ceil: available by that second
          .sort("stamp_ms")
          .group_by("s").agg(pl.col("value").last()).sort("s")
          .filter(pl.col("s") >= end))
    if ok.is_empty():
        return t0, x, []
    s = ok["s"].to_numpy()
    v = ok["value"].to_numpy()
    ext = np.full(int(s[-1]) + 1 - end, np.nan)
    ext[s - end] = v
    gaps, last = [], end - 1
    for t in s:
        if t - last > MAX_GAP_S:
            gaps.append((int(last), int(t)))
        last = t
    return t0, np.concatenate([x, ext]), gaps


def gap_overlaps(ws: int, we: int, gaps: list[tuple[int, int]]) -> bool:
    """True if a window (its warm-up and its span) touches an index gap."""
    return any(a < we and b > ws - GAP_MARGIN_S for a, b in gaps)


def run_one(day: str, name: str, limit: int | None) -> dict:
    t0 = time.time()
    pov, cov = VARIANTS[name]
    params = replace(base_params(), **pov)
    config = replace(BacktestConfig(params=params), **cov)
    ds = load_dec6_dataset(ROOT / "data", day=day)
    i0, arr, gaps = extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    risk = Risk(params)
    rows = []
    skipped_gap = 0
    for i, r in enumerate(ds.windows.iter_rows(named=True)):
        if limit and i >= limit:
            break
        ws_, we_ = int(r["window_start"]), int(r["window_end"])
        if gap_overlaps(ws_, we_, gaps):
            skipped_gap += 1
            continue
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if bk is None or fl is None:
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        w = simulate_window(bk, fl, slug=slug, window_start=int(r["window_start"]),
                            window_end=int(r["window_end"]), k=k, up_won=bool(r["up_won"]),
                            index_prints=ds.index_prints, spot_updates=ds.spot_updates,
                            config=config, risk=risk)
        a = w.attribution
        rows.append({
            "slug": slug, "pnl": w.net_settlement_pnl, "fills": len(w.fills),
            "contracts": sum(f.qty for f in w.fills), "peak_q": w.peak_abs_q,
            "exits": w.exits_triggered, "exit_fees": w.exit_fees_usd,
            "rt": getattr(a, "round_trip_pnl", None), "lo": getattr(a, "leftover_pnl", None),
            "uptime": w.quote_uptime_s / max(w.window_duration_s, 1e-9),
            # audit #37: the longest stretch with no book frame inside the window
            "book_gap_s": float(r["max_book_gap_s"]) if r.get("max_book_gap_s") is not None
            else None,
        })
    pn = [x["pnl"] for x in rows]
    n = len(pn)
    sd = statistics.pstdev(pn) if n > 1 else 0.0
    return {
        "day": day, "variant": name, "windows": n, "skipped_gap": skipped_gap,
        "skipped_noncausal": len(ds.dropped_noncausal), "secs": round(time.time() - t0, 1),
        "book_gap_over_60s": sum(1 for x in rows if (x["book_gap_s"] or 0) > 60),
        "total": round(sum(pn), 4), "mean": round(sum(pn) / n, 4) if n else None,
        "se": round(sd / math.sqrt(n), 4) if n else None, "sd": round(sd, 4),
        "worst": round(min(pn), 4) if pn else None,
        "p_lt_minus1": round(sum(1 for x in pn if x < -1) / n, 4) if n else None,
        "fills": sum(x["fills"] for x in rows), "exits": sum(x["exits"] for x in rows),
        "rt_total": round(sum(x["rt"] or 0 for x in rows), 4),
        "lo_total": round(sum(x["lo"] or 0 for x in rows), 4),
        "uptime": round(statistics.mean(x["uptime"] for x in rows), 4) if rows else None,
        "per_window": rows,
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", default="2026-12-06,2026-12-07")
    ap.add_argument("--variants", default=",".join(VARIANTS))
    ap.add_argument("--out", default="reports/sim_sweep_20261208.jsonl")
    ap.add_argument("--jobs", type=int, default=12)
    ap.add_argument("--limit", type=int, default=None)
    a = ap.parse_args()
    out = ROOT / a.out
    out.parent.mkdir(parents=True, exist_ok=True)
    jobs = [(d, v) for d in a.days.split(",") for v in a.variants.split(",")]
    with ProcessPoolExecutor(max_workers=a.jobs) as ex, out.open("a") as fh:
        futs = {ex.submit(run_one, d, v, a.limit): (d, v) for d, v in jobs}
        for f in as_completed(futs):
            d, v = futs[f]
            try:
                res = f.result()
            except Exception as e:  # report and keep going
                res = {"day": d, "variant": v, "error": repr(e)[:500]}
            fh.write(json.dumps(res) + "\n")
            fh.flush()
            summ = {k: res.get(k) for k in ("day", "variant", "windows", "skipped_gap", "skipped_noncausal",
                                            "book_gap_over_60s", "total", "mean",
                                            "se", "worst", "p_lt_minus1", "fills", "exits",
                                            "secs", "error") if k in res}
            print(json.dumps(summ), flush=True)


if __name__ == "__main__":
    main()
