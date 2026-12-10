# ruff: noqa: E501
"""The honest late-signal test: replay windows covered by the fast-feed recorder with the sim's
spot stream swapped for the real fast feeds (no synthetic lead).

Spot sources: "at" = Coinbase Advanced Trade (what the sim and the old live app use), "cbx" =
Coinbase Exchange ticker mid, "bus" = Binance.US BTC-USD book mid; each stamped with our local
receive time. x model_weight 0 / 0.25 / 0.5, live posture (band exception, T-90 flatten, fee 0.11).
Gemini audit #11: every weight is paired per window against w=0 on the SAME feed (the old script
paired against at/w0, which mixes the feed effect into the weight effect). The config is the bench
base (rb.base(): live_cadence on, queue_credit off), and the lock, ramp, flatten and band switches
are read from the live params (lock_win_c, close_ramp_c, flatten_at_s, reduce_outside_band, ...),
not hard-coded. Needs the day's Time & Sales (lands ~6:30 PM ET).

    nice -n 19 uv run python scripts/fastfeed_replay_20261209.py --day 2026-12-09
"""
from __future__ import annotations

import argparse
import gzip
import json
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from pathlib import Path

import numpy as np

sys.path.insert(0, "scripts")
import room_bench as rb  # noqa: E402
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import load_dec6_dataset, simulate_window  # noqa: E402
from strategy.live.risk import Risk  # noqa: E402

FEEDS = {"cbx": "coinbase_exch", "bus": "binanceus_usd"}
WEIGHTS = (0.0, 0.25, 0.5)


def bench_setup(w: float):
    """Live params (fee as the bench pays it) with model_weight w, and the bench base config:
    the sim switches that share a name with a live param follow the live params (rb.base)."""
    live, cfg = rb.base()
    params = replace(live, model_weight=w, ab=())
    return params, replace(cfg, params=params)


def fast_series(name: str) -> list[tuple[int, float]]:
    out = []
    for f in sorted(Path("data/fastfeeds").glob("date=*/*.jsonl.gz")):
        try:
            with gzip.open(f, "rt") as fh:
                for line in fh:
                    d = json.loads(line)
                    if d["f"] == name:
                        out.append((int(d["r"]), (d["b"] + d["a"]) / 2))
        except EOFError:
            pass
    out.sort()
    return out


def covered(series: list[tuple[int, float]], ws: int, we: int) -> bool:
    t = np.array([x for x, _ in series], dtype=np.int64)
    i0, i1 = np.searchsorted(t, (ws - 120) * 1000), np.searchsorted(t, we * 1000)
    if i1 - i0 < 500:
        return False
    return bool(np.diff(t[i0:i1]).max(initial=0) < 5000)


def job(args) -> list[dict]:
    day, src, w = args
    params, config = bench_setup(w)
    ds = load_dec6_dataset(sw.ROOT / "data", day=day)
    i0, arr, gaps = sw.extend_index(*ds.index_prints)
    ds = replace(ds, index_prints=(i0, arr))
    feeds = {k: fast_series(v) for k, v in FEEDS.items()}
    spot = ds.spot_updates if src == "at" else feeds[src]
    risk = Risk(params)
    rows = []
    for r in ds.windows.iter_rows(named=True):
        ws, we = int(r["window_start"]), int(r["window_end"])
        slug = str(r["slug"])
        bk, fl = ds.books_by_slug.get(slug), ds.fills_by_slug.get(slug)
        if bk is None or fl is None or any(a < we and b > ws - 600 for a, b in gaps):
            continue
        if not all(covered(s, ws, we) for s in feeds.values()):
            continue
        k = float(r["price_to_beat"]) if r["price_to_beat"] is not None else None
        res = simulate_window(bk, fl, slug=slug, window_start=ws, window_end=we, k=k,
                              up_won=bool(r["up_won"]), index_prints=ds.index_prints,
                              spot_updates=spot, config=config, risk=risk)
        rows.append({"slug": slug, "pnl": res.net_settlement_pnl, "fills": len(res.fills)})
    return [{"src": src, "w": w, **x} for x in rows]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--day", default="2026-12-09")
    a = ap.parse_args()
    combos = [(a.day, s, w) for s in ("at", "cbx", "bus") for w in WEIGHTS]
    with ProcessPoolExecutor(4) as ex:
        res = [r for rs in ex.map(job, combos) for r in rs]
    R: dict[tuple, dict] = {}
    for x in res:
        R.setdefault((x["src"], x["w"]), {})[x["slug"]] = x
    slugs = sorted(set.intersection(*[set(v) for v in R.values()]))
    live, cfg = rb.base()
    print(f"{a.day}: windows covered by all feeds {len(slugs)}")
    print(f"  live switches: lock_win_c {live.lock_win_c} close_ramp_c {live.close_ramp_c} "
          f"flatten_at_s {live.flatten_at_s} reduce_outside_band {cfg.reduce_outside_band} "
          f"band [{live.min_abs_moneyness}, {live.max_abs_moneyness}]; base config "
          f"live_cadence {cfg.live_cadence} queue_credit {cfg.queue_credit}")
    rng = np.random.default_rng(3)
    for (src, w), v in sorted(R.items()):
        # Gemini audit #11: each weight against w=0 on the same feed (the w=0 row is its own reference).
        ref = R[(src, 0.0)]
        b = np.array([ref[s]["pnl"] for s in slugs])
        p = np.array([v[s]["pnl"] for s in slugs])
        tr = np.array([v[s]["fills"] > 0 for s in slugs])
        d = p - b
        bs = [d[rng.integers(0, len(d), len(d))].mean() for _ in range(4000)]
        print(f"  {src:>3} w{w:<4}: mean {100 * p.mean():+6.2f}c sd ${p.std():.2f} win% traded {100 * np.mean(p[tr] > 0):5.1f} (n {tr.sum()}) "
              f"| vs same-feed w0 {100 * d.mean():+6.2f}c [{100 * np.percentile(bs, 2.5):+.2f}, {100 * np.percentile(bs, 97.5):+.2f}]")


if __name__ == "__main__":
    main()
