# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: how many markouts are silently missing, and whether the missing ones are a selected set.

The app writes a mark at horizon h only when the venue mid at t + h exists (app.py:1231-1245,
books.py:105 mid_at returns None when the frame at t + h is one-sided). A mark that is never
written leaves no trace: pilot_report counts only dropped-late marks, not missing ones. This script
takes every non-ghost fill of all collected runs whose window was still open at t + h, and checks
whether the mark exists. For missing marks it reads the decision row at t + h (the book state the
app saw). It then compares the 5 s markout of fills that have a 30 s mark with those that lack one.

Usage: uv run python scripts/audit_r8/w7_c_mark_coverage.py
"""

from __future__ import annotations

import bisect
import glob
import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")


def rows(prefix: str) -> list[dict]:
    out = []
    for p in sorted(glob.glob(str(LIVE / f"{prefix}_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def main() -> None:
    fl = rows("fills")
    dec = rows("decisions")
    fills = [r for r in fl if r.get("kind") == "fill" and not (r.get("ghost") or r.get("t_src") == "ghost")]
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in fl:
        if r.get("kind") == "mark":
            marks[r["id"]][r["h"]] = r
    by_run: dict[str, list[dict]] = defaultdict(list)
    for d in dec:
        by_run[d["run"]].append(d)
    for v in by_run.values():
        v.sort(key=lambda d: d["t"])
    stats: Counter = Counter()
    miss_state: Counter = Counter()
    sel: dict[str, list[tuple[float, float]]] = {"has30": [], "no30": []}
    # 5 s markout (cents, qty-weighted later) for fills with / without a 30 s mark
    for f in fills:
        ds = by_run.get(f["run"], [])
        ts = [d["t"] for d in ds]
        has = marks.get(f["fid"], {})
        for h in (1, 5, 30, 60):
            if f["t"] + h >= f["window_end"]:
                stats[f"h{h} window closed at t+h: skipped"] += 1
                continue
            stats[f"h{h} eligible"] += 1
            if str(h) in has:
                stats[f"h{h} marked"] += 1
            else:
                stats[f"h{h} MISSING"] += 1
                i = bisect.bisect_right(ts, f["t"] + h) - 1
                state = ds[i]["key"] if i >= 0 else "no decision"
                miss_state[(h, state)] += 1
        m5 = has.get("5")
        if m5 is not None:
            sel["has30" if "30" in has else "no30"].append((m5["cents"], f["qty"]))
    print(f"non-ghost fills: {len(fills)} over {len(by_run)} runs")
    for k in sorted(stats):
        print(f"  {k}: {stats[k]}")
    print("missing marks by decision state at t+h (horizon, state: count):")
    for k, v in sorted(miss_state.items(), key=lambda kv: -kv[1])[:12]:
        print(f"  {k}: {v}")
    for name, xs in sel.items():
        if xs:
            q = sum(c * w for c, w in xs) / sum(w for _, w in xs)
            print(f"5 s markout, fills {name}: n={len(xs)} qty-weighted mean {q:+.2f} c "
                  f"(unweighted median {statistics.median(c for c, _ in xs):+.1f})")


if __name__ == "__main__":
    main()
