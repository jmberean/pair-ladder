"""W3.2 (own check): HAR-5s at app start. How much history, and what does a partial 6 h window do?

Facts from the code (read, see the report): IndexFeed.sigma() uses HAR only once
`har_active` (index_feed.py:96-97, 270-274); `_update_har` activates after 1800 s of 5 s returns
(HAR_WARMUP_S, index_feed.py:42, 212-226). Its 21600 s term is `sum / len(deque)` over whatever
history the feed holds (index_feed.py:220), so before 6 h of prints exist the 6 h feature is an
average over the available span, not the 6 h average the HAR weights were fitted on.

This script measures:
  A  coverage of recorded whole-second prints (brti_proxy_ws) before each live run start:
     30 min, 6 h (what seeding from disk could supply);
  B  the effect of a partial 6 h term: on times with full 6 h history, HAR with the 21600 s
     term replaced by the mean over the last L seconds (L = 1800, 4800), against the full HAR.
     Uses model/volatility.py (realized_variance, predict_har, HAR5_300S_FIT), the same
     numbers as index_feed.py (subsampled 5 s RV, linear QLIKE HAR).

Run starts come from the first decision of each run (data/live_us/live/decisions_*.jsonl).
"""

from __future__ import annotations

import glob
import json
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np
import polars as pl

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from model.volatility import predict_har, realized_variance  # noqa: E402
from strategy.live.index_feed import HAR5_300S_FIT  # noqa: E402

WINDOWS = HAR5_300S_FIT.windows_s   # (60, 300, 1800, 21600)
W = HAR5_300S_FIT.weights


def load_prints() -> tuple[np.ndarray, np.ndarray]:
    files = sorted(glob.glob(str(ROOT / "data/index/btc-usd/brti_proxy_ws/**/*.parquet"), recursive=True))
    df = (pl.concat([pl.read_parquet(f, columns=["calc_ms", "value"]) for f in files])
          .filter((pl.col("calc_ms") % 1000 == 0) & pl.col("value").is_not_null())
          .select((pl.col("calc_ms") // 1000).alias("s"), "value").unique("s").sort("s"))
    return df["s"].to_numpy().astype(np.int64), df["value"].to_numpy().astype(float)


def run_starts() -> dict[str, float]:
    first: dict[str, float] = {}
    for path in sorted(glob.glob(str(ROOT / "data/live_us/live/decisions_*.jsonl"))):
        with open(path) as f:
            for line in f:
                r = json.loads(line)
                if r.get("kind") == "decision":
                    t = float(r["t"])
                    if r["run"] not in first or t < first[r["run"]]:
                        first[r["run"]] = t
    return first


def part_a(s_all: np.ndarray) -> None:
    print("=== A. history available before each live run start (brti_proxy_ws whole seconds) ===")
    for run, t0 in sorted(run_starts().items(), key=lambda x: x[1]):
        t0i = int(np.floor(t0))
        n30 = int(np.sum((s_all >= t0i - 1800) & (s_all < t0i)))
        n6 = int(np.sum((s_all >= t0i - 21600) & (s_all < t0i)))
        print(f"  {run}: 30 min {n30:5d}/1800 ({100 * n30 / 1800:5.1f}%)   "
              f"6 h {n6:6d}/21600 ({100 * n6 / 21600:5.1f}%)")


def part_b(s_all: np.ndarray, v_all: np.ndarray) -> None:
    print("\n=== B. partial 6 h term vs full 6 h term in HAR-5s (times with full 6 h history) ===")
    # contiguous, gap-free stretches (forward-filled 1-s grid), as index_feed sees them
    brk = np.flatnonzero(np.diff(s_all) > 10)
    starts = np.concatenate(([0], brk + 1))
    ends = np.concatenate((brk + 1, [s_all.size]))
    rel: dict[int, list[float]] = defaultdict(list)
    n_full = 0
    for st, en in zip(starts, ends, strict=True):
        t_seg, v_seg = s_all[st:en], v_all[st:en]
        if t_seg[-1] - t_seg[0] < 21600 + 1800:
            continue
        grid = np.arange(t_seg[0], t_seg[-1] + 1)
        pmap = dict(zip(t_seg.tolist(), v_seg.tolist(), strict=True))
        x = np.array([pmap.get(int(t), np.nan) for t in grid])
        idx = np.where(np.isnan(x), 0, np.arange(x.size))
        np.maximum.accumulate(idx, out=idx)
        x = x[idx]
        rv = np.column_stack([realized_variance(x, ret_s=5, window_s=w) for w in WINDOWS])
        full = predict_har(rv, HAR5_300S_FIT)
        for L in (1800, 4800):
            # 6 h term replaced by the mean of the last L seconds of 5 s returns (what the live
            # deque holds when only L s of history exist), other terms unchanged
            part = realized_variance(x, ret_s=5, window_s=L)
            rv_p = rv.copy()
            rv_p[:, 3] = part
            pred = predict_har(rv_p, HAR5_300S_FIT)
            ok = np.isfinite(full) & np.isfinite(pred) & (np.arange(x.size) >= 21600)
            rel[L].extend((pred[ok] / full[ok] - 1.0).tolist())
        n_full += int(np.isfinite(full).sum())
    print(f"  seconds evaluated with full 6 h history: {n_full}")
    for L, vals in rel.items():
        a = np.array(vals)
        print(f"  6 h term from last {L} s instead of 6 h: HAR variance changes by median "
              f"{100 * np.median(a):+.2f}%, p10 {100 * np.percentile(a, 10):+.2f}%, "
              f"p90 {100 * np.percentile(a, 90):+.2f}%  (sigma: about half of that)")


if __name__ == "__main__":
    s_all, v_all = load_prints()
    part_a(s_all)
    part_b(s_all, v_all)
