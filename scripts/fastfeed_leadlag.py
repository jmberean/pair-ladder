# ruff: noqa: E501
"""Do the newly recorded public feeds (scripts/record_fast_feeds.py) move before the Polymarket US
BTC 5m book? Same jump study as analytics/leadlag.py (2c+ venue mid moves within 300 ms, pre-jump
mid in the quoting band), with the new feeds next to the ones we already record. Also: feed vs
feed lead on 100 ms returns (lag that maximises correlation).

    uv run python scripts/fastfeed_leadlag.py --start 2026-12-09T13:48 --end 2026-12-09T14:48
"""
from __future__ import annotations

import argparse
import gzip
import json
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from analytics.leadlag import _by_window, cluster_boot, feed_path, find_jumps, venue_path
from analytics.tape import Series, load_tape

LAGS = (-500, -250, 0, 250, 500, 1000, 1500, 2000)


def load_new(start_ms: int, end_ms: int) -> dict[str, Series]:
    rows: dict[str, list[tuple[int, float]]] = {}
    for f in sorted(Path("data/fastfeeds").glob("date=*/*.jsonl.gz")):
        try:
            with gzip.open(f, "rt") as fh:
                for line in fh:
                    d = json.loads(line)
                    if start_ms - 600_000 <= d["r"] <= end_ms:
                        rows.setdefault(d["f"], []).append((d["r"], (d["b"] + d["a"]) / 2))
        except EOFError:
            pass
    out = {}
    for k, v in rows.items():
        a = np.array(sorted(v))
        out[k] = Series(a[:, 0].astype(np.int64), a[:, 1].astype(np.float64))
    return out


def ms(s: str) -> int:
    return int(datetime.fromisoformat(s).replace(tzinfo=UTC).timestamp() * 1000)


def xlead(a: Series, b: Series, t0: int, t1: int, step: int = 100, max_lag: int = 3000) -> tuple[int, float]:
    """Lag (ms) by which `a` leads `b` that maximises corr of step-ms log returns."""
    grid = np.arange(t0, t1, step, dtype=np.float64)
    ra = np.diff(np.log(a.asof(grid)))
    best = (0, -1.0)
    for lag in range(-max_lag, max_lag + 1, step):
        rb = np.diff(np.log(b.asof(grid + lag)))
        m = np.isfinite(ra) & np.isfinite(rb)
        if m.sum() > 100:
            c = float(np.corrcoef(ra[m], rb[m])[0, 1])
            if c > best[1]:
                best = (lag, c)
    return best


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    a = ap.parse_args()
    t0, t1 = ms(a.start), ms(a.end)
    tape = load_tape("data", "btc-5m", start_ms=t0, end_ms=t1)
    feeds = {"nowcast": tape.nowcast, "cb_spot(AT)": tape.cb_spot, "bip": tape.bip, **load_new(t0, t1)}
    feeds = {k: Series(np.asarray(s.t_ms, dtype=np.int64), np.asarray(s.v, dtype=np.float64)) for k, s in feeds.items()}
    slugs = [w.slug for w in tape.windows]
    ev = [(i, w, j) for i, w in enumerate(tape.windows) for j in find_jumps(w)]
    print(f"windows {len(tape.windows)}, jumps {len(ev)}, mean jump {np.mean([e[2].size_c for e in ev]):.2f}c")
    wi = np.array([e[0] for e in ev])
    print("implied move in cents at each lag from t0-500ms (venue jump at 0), window-clustered mean [95%]")
    print(f"{'lag ms':>14}" + "".join(f"{x:>9}" for x in LAGS))
    rows = {"venue": np.array([venue_path(w, j, LAGS) for _, w, j in ev])}
    for k, s in feeds.items():
        rows[k] = np.array([feed_path(s, j, LAGS) for _, w, j in ev])
    for k, mat in rows.items():
        cells = []
        for c in range(len(LAGS)):
            v = mat[:, c]
            m = np.isfinite(v)
            est, lo, hi = cluster_boot(_by_window(v, wi, slugs, m), reps=1000, seed=1)
            cells.append(f"{est:9.2f}")
        print(f"{k:>14}" + "".join(cells))
    print("\nfeed vs feed: lag (ms) by which the row leads cb_spot(AT), and corr of 100 ms returns")
    for k, s in feeds.items():
        if k != "cb_spot(AT)":
            lag, c = xlead(s, feeds["cb_spot(AT)"], t0, t1)
            print(f"  {k:>14}: leads by {lag:+5d} ms (corr {c:.2f})")


if __name__ == "__main__":
    main()
