"""What a same-side fill pause and an earlier stop would have removed from the live BTC 5m fills.

Read-only on data/live_us/live/fills_*.jsonl. A maker fill is "blocked" by:
- pause P: another fill on the same side of the same window, in the same run, within P seconds
  after the last fill the rule kept (a sequential replay, so a blocked fill does not extend it);
- stop S: fewer than S seconds to the close at the fill.
For each rule: the blocked fills' settle and 5 s marks (cents per contract), and the P&L change
per window from removing them (USD, + means the rule would have helped), with a window-clustered
t interval (G - 1 df). Removing a fill also removes its later effect on inventory; this replay
ignores that and any fill the freed quote would have taken instead (PLAUSIBLE at best).

uv run python scripts/r9_fill_pause_stop_replay.py
"""
from __future__ import annotations

import glob
import json
import math
import statistics
from collections import defaultdict

from scipy import stats

FILES = sorted(glob.glob("data/live_us/live/fills_*.jsonl"))


def load():
    fills, marks = {}, defaultdict(dict)
    for path in FILES:
        with open(path) as fh:
            lines = fh.readlines()
        for line in lines:
            r = json.loads(line)
            if r.get("kind") == "fill":
                if r.get("exit") or r.get("ghost") or "btc-updown-5m" not in r.get("slug", ""):
                    continue
                fills[r["fid"]] = r
            elif r.get("kind") == "mark":
                marks[r["id"]][str(r["h"])] = r.get("cents")
    out = []
    for fid, r in fills.items():
        m = marks.get(fid, {})
        out.append({**r, "settle_c": m.get("settle"), "m5_c": m.get("5")})
    return sorted(out, key=lambda r: r["t"])


def ci(xs):
    g = len(xs)
    if g < 2:
        return (float("nan"),) * 3
    m, sd = statistics.mean(xs), statistics.stdev(xs)
    h = stats.t.ppf(0.975, g - 1) * sd / math.sqrt(g)
    return m, m - h, m + h


def summarise(name, rows, blocked):
    b = [r for r in rows if r["fid"] in blocked]
    windows = defaultdict(float)
    for r in rows:
        windows[(r["run"], r["slug"])] += 0.0
    for r in b:
        if r["settle_c"] is not None:
            windows[(r["run"], r["slug"])] -= r["qty"] * r["settle_c"] / 100
    eff = list(windows.values())
    s = [r["settle_c"] for r in b if r["settle_c"] is not None]
    k = [r["settle_c"] for r in rows if r["fid"] not in blocked and r["settle_c"] is not None]
    m5 = [r["m5_c"] for r in b if r["m5_c"] is not None]
    m, lo, hi = ci(eff)
    bw = len({(r["run"], r["slug"]) for r in b})
    print(f"{name:14s} blocked {len(b):4d} fills in {bw:3d} windows | blocked settle "
          f"{statistics.mean(s) if s else float('nan'):+6.2f}c, kept {statistics.mean(k):+6.2f}c"
          f" | blocked 5 s {statistics.mean(m5) if m5 else float('nan'):+6.2f}c | "
          f"gain per window ${m:+.4f} [{lo:+.4f}, {hi:+.4f}] G={len(eff)}, total ${sum(eff):+.2f}")


def pause_blocked(rows, p):
    last, out = {}, set()
    for r in rows:
        key = (r["run"], r["slug"], r["side"])
        t0 = last.get(key)
        if t0 is not None and r["t"] - t0 < p:
            out.add(r["fid"])
        else:
            last[key] = r["t"]
    return out


def main():
    rows = load()
    with_settle = [r for r in rows if r["settle_c"] is not None]
    print(f"{len(rows)} live BTC 5m maker fills ({len(with_settle)} with a settle mark), "
          f"{len({(r['run'], r['slug']) for r in rows})} windows, files {FILES}")
    for p in (5, 10, 15, 30):
        summarise(f"pause {p} s", rows, pause_blocked(rows, p))
    for s in (15, 30, 45, 60):
        summarise(f"stop {s} s", rows, {r["fid"] for r in rows
                                       if r.get("t_to_close") is not None and r["t_to_close"] < s})
    for p, s in ((15, 30), (15, 60), (10, 30)):
        b = pause_blocked(rows, p) | {r["fid"] for r in rows
                                      if r.get("t_to_close") is not None and r["t_to_close"] < s}
        summarise(f"p{p}+s{s}", rows, b)


if __name__ == "__main__":
    main()
