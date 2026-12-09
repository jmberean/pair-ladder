# ruff: noqa: E501
"""Controls for the Dec 9 fast-feed lead screen (scripts/fastfeed_leadlag.py), asked by room infolag2.

1. Shuffled timestamps: the same venue jumps, but each feed's series shifted by a random 30 to 120 s,
   so any "move at t0" is chance. The real at-t0 pickup must clear this null.
2. Reverse conditioning: jumps picked on each feed instead of the venue (implied move >= 2c within
   300 ms, by the model delta), then the venue's path around them. If a feed led the venue, the venue
   would move after the feed's jump; picking on the venue alone flatters the venue.

    uv run python scripts/fastfeed_lead_control.py --start 2026-12-09T13:49 --end 2026-12-09T14:48
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

from analytics.leadlag import feed_path, find_jumps, venue_path
from analytics.tape import Series, load_tape

sys.path.insert(0, str(Path(__file__).parent))
from fastfeed_leadlag import load_new, ms  # noqa: E402

LAGS = (-500, -250, 0, 250, 500, 1000)


def shifted(s: Series, d_ms: float) -> Series:
    return Series(np.asarray(s.t_ms, dtype=np.int64) + int(d_ms), np.asarray(s.v, dtype=np.float64))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--reps", type=int, default=200)
    a = ap.parse_args()
    t0, t1 = ms(a.start), ms(a.end)
    tape = load_tape("data", "btc-5m", start_ms=t0, end_ms=t1)
    feeds = {"nowcast": tape.nowcast, "cb_spot(AT)": tape.cb_spot, **load_new(t0, t1)}
    feeds = {k: Series(np.asarray(s.t_ms, dtype=np.int64), np.asarray(s.v, dtype=np.float64)) for k, s in feeds.items()}
    ev = [(w, j) for w in tape.windows for j in find_jumps(w)]
    print(f"venue jumps {len(ev)}")
    rng = np.random.default_rng(9)

    print("\n1. move at t0 (cents, sign-adjusted): real vs shuffled-timestamp null (mean, 95th pct)")
    for k, s in feeds.items():
        real = np.nanmean([feed_path(s, j, (0,))[0] for _, j in ev])
        null = []
        for _ in range(a.reps):
            d = rng.uniform(30_000, 120_000) * rng.choice((-1, 1))
            sh = shifted(s, d)
            null.append(np.nanmean([feed_path(sh, j, (0,))[0] for _, j in ev]))
        null = np.array(null)
        print(f"  {k:>15}: real {real:5.2f}c   null mean {null.mean():+.2f}c, 95th {np.percentile(null, 95):.2f}c, p={np.mean(null >= real):.3f}")

    print("\n2. venue path around each feed's own jumps (implied >= 2c within 300 ms), cents, sign-adjusted by the feed's jump")
    print(f"{'lag ms':>17}" + "".join(f"{x:>8}" for x in LAGS))
    for k, s in feeds.items():
        paths, feedp = [], []
        for w in tape.windows:
            g = np.arange(w.start * 1000 + 20_000, w.end * 1000 - 15_000, 100, dtype=np.float64)
            v = s.asof(g)
            pre = s.asof(g - 300)
            dl = w.delta_at(g)
            mv = (v - pre) / pre * 1e4 * dl
            mid = w.mid.asof(g)
            ok = np.isfinite(mv) & (np.abs(mv) >= 2.0) & (np.abs(mid - 0.5) >= 0.08) & (np.abs(mid - 0.5) <= 0.42)
            last = -1e18
            for i in np.nonzero(ok)[0]:
                if g[i] - last < 10_000:
                    continue
                last = g[i]
                sign = np.sign(mv[i])
                base = w.mid.asof(g[i] - 500)[0]
                paths.append(sign * (w.mid.asof(g[i] + np.array(LAGS, float)) - base) * 100)
                fb = s.asof(g[i] - 500)[0]
                feedp.append(sign * (s.asof(g[i] + np.array(LAGS, float)) - fb) / fb * 1e4 * dl[i])
        P, F = np.array(paths), np.array(feedp)
        if not len(P):
            continue
        print(f"  {k:>15} n={len(P):3d}")
        print(f"{'feed':>17}" + "".join(f"{x:8.2f}" for x in np.nanmean(F, axis=0)))
        print(f"{'venue':>17}" + "".join(f"{x:8.2f}" for x in np.nanmean(P, axis=0)))
    # the venue's own path around its jumps, for reference
    V = np.array([venue_path(w, j, LAGS) for w, j in ev])
    print("\n  venue around its own jumps: " + " ".join(f"{x:.2f}" for x in np.nanmean(V, axis=0)))


if __name__ == "__main__":
    main()
