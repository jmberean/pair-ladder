"""W3.1 (own check): does the venue mid move as much, in z, as the model's z (beta = 1)?

Question: strategy/live/fair.py:spot_propagated_mid shifts the venue mid by the model's z move
since the book frame, i.e. it assumes the market's z responds to spot with beta = 1. Regress
the mid's z change on the model's z change over 1 to 5 s (through origin, window-clustered).
beta < 1 means the market moves less than the model: the propagation overshoots.

Two sources, never pooled:
  live   data/live_us/live/model_*.jsonl 'series' rows (1 Hz, live p_model and venue mid as the
         app saw them on 2026-12-07 and 2026-12-08). Mid is the book at the tick, so it is
         stale between venue frames.
  tape   analytics/tape.py clean recorded BTC-5m windows (US books, index proxy, 20 ms nowcast,
         EWMA sigma, K from the venue). The mid is the venue's own frames, so it is exact in time.

Two estimators per horizon h (pairs with a second at t+h, +-0.5 s):
  all    every pair: includes seconds in which the venue mid did not change (stale zeros), which
         biases beta toward 0 (attenuation). Reported as a lower bound.
  moved  only pairs in which the venue mid changed between the two seconds. Conditioning on a
         change is selective (quotes move when the market moves), so read it as a second view.

Buckets: |z_model - z_mid| (what propagation must cover); vol ratio z_model / z_mid (equal to
implied sigma / model sigma when both share the model's mean, see notes in the report);
time left. Intervals: window-clustered cluster-t (census/stats.py:cluster_t_ratio); windows with
no pair in a bucket are dropped from that bucket.
"""

from __future__ import annotations

import glob
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
from scipy.stats import norm

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from census.stats import cluster_t_ratio  # noqa: E402

HORIZONS = (1.0, 2.0, 5.0)
MIN_LEFT_S = 20.0


def probit(p):
    return norm.ppf(np.clip(p, 1e-6, 1 - 1e-6))


def ratio_ci(num_w: list[float], den_w: list[float]) -> tuple[float, float, float, int]:
    if len(num_w) < 2:
        return math.nan, math.nan, math.nan, len(num_w)
    return cluster_t_ratio(num_w, den_w)


class Acc:
    """Per-window sums of dz_mid * dz_model and dz_model^2, one list per bucket."""

    def __init__(self) -> None:
        self.num: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.den: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        self.n: dict[str, int] = defaultdict(int)

    def add(self, bucket: str, win: str, dzm: np.ndarray, dzp: np.ndarray) -> None:
        if dzm.size == 0:
            return
        self.num[bucket][win] += float(np.dot(dzm, dzp))
        self.den[bucket][win] += float(np.dot(dzp, dzp))
        self.n[bucket] += int(dzm.size)

    def report(self, bucket: str) -> str:
        wins = sorted(self.num[bucket])
        num = [self.num[bucket][w] for w in wins]
        den = [self.den[bucket][w] for w in wins]
        b, lo, hi, _ = ratio_ci(num, den)
        if not math.isfinite(b):
            return f"n_win={len(wins)} n_obs={self.n[bucket]} (too few)"
        return f"beta={b:+.3f} [{lo:+.3f}, {hi:+.3f}] (win={len(wins)}, obs={self.n[bucket]})"


def buckets_for(zp: np.ndarray, zm: np.ndarray, left: np.ndarray) -> dict[str, np.ndarray]:
    gap = np.abs(zp - zm)
    out: dict[str, np.ndarray] = {
        "gap<0.25": gap < 0.25,
        "gap 0.25-0.75": (gap >= 0.25) & (gap < 0.75),
        "gap>=0.75": gap >= 0.75,
        "left 20-100s": left < 100,
        "left 100-200s": (left >= 100) & (left < 200),
        "left 200-300s": left >= 200,
    }
    ok_ratio = (np.abs(zm) >= 0.2) & (np.sign(zm) == np.sign(zp)) & (np.abs(zp) >= 0.2)
    ratio = np.where(ok_ratio, zp / np.where(np.abs(zm) > 0, zm, 1.0), np.nan)
    # vol ratio z_model / z_mid = sigma_implied / sigma_model (same mean). > 1.33: the market's
    # implied vol is above the model's, so the model is more sure (narrower) and its z moves
    # more per spot move than the market's: propagation should overshoot (beta < 1).
    # < 0.75: the model is less sure and its z under-moves: beta > 1.
    out["ratio<0.75 (model less sure)"] = ratio < 0.75
    out["ratio 0.75-1.33"] = (ratio >= 0.75) & (ratio <= 1.33)
    out["ratio>1.33 (model more sure)"] = ratio > 1.33
    return out


def live_part() -> None:
    print("=== LIVE (model_*.jsonl series, 1 Hz, venue mid as the tick saw it) ===")
    rows: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/model_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "series" and r.get("p_model") is not None and r.get("mid") is not None:
                    rows[(r["run"], r["slug"])].append(r)
    n_rows = sum(len(v) for v in rows.values())
    print(f"windows with model and mid: {len(rows)}; rows: {n_rows}")
    for h in HORIZONS:
        acc_all, acc_mv = Acc(), Acc()
        n_pairs = n_moved = 0
        for (run, slug), recs in rows.items():
            recs.sort(key=lambda x: x["t"])
            t = np.array([x["t"] for x in recs])
            p = np.array([x["p_model"] for x in recs], float)
            m = np.array([x["mid"] for x in recs], float)
            left = np.array([x["left_s"] for x in recs], float)
            ok = (p > 0.005) & (p < 0.995) & (m > 0.015) & (m < 0.985) & (left >= MIN_LEFT_S)
            i = np.flatnonzero(ok)
            j = np.searchsorted(t, t[i] + h - 0.5, side="left")
            good = j < t.size
            j = np.where(good, j, 0)
            good &= (t[j] <= t[i] + h + 0.5) & ok[j]
            i, j = i[good], j[good]
            if i.size == 0:
                continue
            zm0, zm1 = probit(m[i]), probit(m[j])
            zp0, zp1 = probit(p[i]), probit(p[j])
            dzm, dzp = zm1 - zm0, zp1 - zp0
            moved = m[j] != m[i]
            n_pairs += i.size
            n_moved += int(moved.sum())
            key = f"{run}:{slug}"
            for acc, sel in ((acc_all, np.ones(i.size, bool)), (acc_mv, moved)):
                if not sel.any():
                    continue
                acc.add("ALL", key, dzm[sel], dzp[sel])
                for label, mask in buckets_for(zp0[sel], zm0[sel], left[i][sel]).items():
                    acc.add(label, key, dzm[sel][mask], dzp[sel][mask])
        print(f"\n--- h = {h:.0f} s: pairs={n_pairs}, venue mid changed in {n_moved} "
              f"({100 * n_moved / max(n_pairs, 1):.1f}%) ---")
        for name, acc in (("all pairs", acc_all), ("moved pairs", acc_mv)):
            print(f"  [{name}] overall: {acc.report('ALL')}")
            for label in ("gap<0.25", "gap 0.25-0.75", "gap>=0.75", "ratio<0.75 (model less sure)",
                          "ratio 0.75-1.33", "ratio>1.33 (model more sure)",
                          "left 20-100s", "left 100-200s", "left 200-300s"):
                print(f"    {label:30s}: {acc.report(label)}")


def live_slugs() -> set[str]:
    out = set()
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/model_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "series" and r.get("p_model") is not None:
                    out.add(r["slug"])
    return out


def tape_part(only_live_slugs: bool = False) -> None:
    from analytics.tape import load_tape  # heavy: reads the US books and index parquet

    print("\n=== TAPE (analytics/tape.py clean recorded windows) ===")
    tape = load_tape(ROOT / "data", "btc-5m", with_model=True)
    print(f"clean windows: {len(tape.windows)}; dropped: {len(tape.dropped)}")
    if only_live_slugs:
        keep = live_slugs()
        tape.windows = [w for w in tape.windows if w.slug in keep]
        print(f"restricted to the {len(tape.windows)} clean windows that the live series also covers")
    for h in HORIZONS:
        acc_all, acc_mv = Acc(), Acc()
        n_pairs = n_moved = 0
        for w in tape.windows:
            s = w.grid_s.astype(float)
            pm = w.p_model
            mid = w.mid.asof(s * 1000.0, max_age_ms=2000.0)
            left = w.end - s
            ok = np.isfinite(pm) & np.isfinite(mid) & (pm > 0.005) & (pm < 0.995) \
                & (mid > 0.015) & (mid < 0.985) & (left >= MIN_LEFT_S)
            i = np.flatnonzero(ok)
            # pair each second with the grid second h seconds later (grid is 1 Hz)
            k = int(round(h))
            j = i + k
            good = (j < s.size)
            i, j = i[good], j[good]
            good = ok[j]
            i, j = i[good], j[good]
            if i.size == 0:
                continue
            zm0, zm1 = probit(mid[i]), probit(mid[j])
            zp0, zp1 = probit(pm[i]), probit(pm[j])
            dzm, dzp = zm1 - zm0, zp1 - zp0
            moved = mid[j] != mid[i]
            n_pairs += i.size
            n_moved += int(moved.sum())
            key = w.slug
            acc_all.add("ALL", key, dzm, dzp)
            for label, mask in buckets_for(zp0, zm0, left[i]).items():
                acc_all.add(label, key, dzm[mask], dzp[mask])
            if moved.any():
                dm, dp = dzm[moved], dzp[moved]
                acc_mv.add("ALL", key, dm, dp)
                for label, mask in buckets_for(zp0[moved], zm0[moved], left[i][moved]).items():
                    acc_mv.add(label, key, dm[mask], dp[mask])
        print(f"\n--- h = {h:.0f} s: pairs={n_pairs}, venue mid changed in {n_moved} "
              f"({100 * n_moved / max(n_pairs, 1):.1f}%) ---")
        for name, acc in (("all pairs", acc_all), ("moved pairs", acc_mv)):
            print(f"  [{name}] overall: {acc.report('ALL')}")
            for label in ("gap<0.25", "gap 0.25-0.75", "gap>=0.75", "ratio<0.75 (model less sure)",
                          "ratio 0.75-1.33", "ratio>1.33 (model more sure)",
                          "left 20-100s", "left 100-200s", "left 200-300s"):
                print(f"    {label:30s}: {acc.report(label)}")


if __name__ == "__main__":
    which = sys.argv[1] if len(sys.argv) > 1 else "both"
    if which in ("live", "both"):
        live_part()
    if which in ("tape", "both"):
        tape_part()
    if which == "tape_live_slugs":
        tape_part(only_live_slugs=True)
