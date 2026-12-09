# ruff: noqa: E501
"""The honest late-signal test: replay windows covered by the fast-feed recorder with the sim's
spot stream swapped for the real fast feeds (no synthetic lead).

Spot sources: "at" = Coinbase Advanced Trade (what the sim and the old live app use), "cbx" =
Coinbase Exchange ticker mid, "bus" = Binance.US BTC-USD book mid; each stamped with our local
receive time. x model_weight 0 / 0.25 / 0.5, live posture (band exception, T-90 flatten, fee 0.11).
Paired per window against at/w0. Needs the day's Time & Sales (lands ~6:30 PM ET).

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
import sim_sweep_20261208 as sw  # noqa: E402

from backtest.sim import BacktestConfig, load_dec6_dataset, simulate_window  # noqa: E402
from strategy.live.risk import Risk  # noqa: E402

FEEDS = {"cbx": "coinbase_exch", "bus": "binanceus_usd"}
WEIGHTS = (0.0, 0.25, 0.5)
LIVE = ({"api_taker_theta": 0.11, "taker_rebate": 0.0}, {"reduce_outside_band": True, "flatten_at_s": 90.0})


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
    params = replace(sw.base_params(), **LIVE[0], model_weight=w, ab=())
    config = replace(BacktestConfig(params=params), **LIVE[1])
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
    base = R[("at", 0.0)]
    slugs = sorted(set.intersection(*[set(v) for v in R.values()]))
    print(f"{a.day}: windows covered by all feeds {len(slugs)}")
    rng = np.random.default_rng(3)
    b = np.array([base[s]["pnl"] for s in slugs])
    for (src, w), v in sorted(R.items()):
        p = np.array([v[s]["pnl"] for s in slugs])
        tr = np.array([v[s]["fills"] > 0 for s in slugs])
        d = p - b
        bs = [d[rng.integers(0, len(d), len(d))].mean() for _ in range(4000)]
        print(f"  {src:>3} w{w:<4}: mean {100 * p.mean():+6.2f}c sd ${p.std():.2f} win% traded {100 * np.mean(p[tr] > 0):5.1f} (n {tr.sum()}) "
              f"| vs at/w0 {100 * d.mean():+6.2f}c [{100 * np.percentile(bs, 2.5):+.2f}, {100 * np.percentile(bs, 97.5):+.2f}]")


if __name__ == "__main__":
    main()
