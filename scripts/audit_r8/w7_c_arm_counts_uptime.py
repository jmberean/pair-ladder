# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: controlled sample per A/B test (runs where the same overrides ran in B), per-window
dispersion of the primary metrics, and the per-window two-sided uptime spread.

Arms come from the window start (strategy/live/params.py arm rule), which the events confirm.
Each test is identified by its `ab` overrides in the manifest. Fill windows per arm and the
window-level sd of 5 s and settle markouts are printed per test, then the two-sided uptime share
per window (decision clock, dt capped at 5 s) with its window-level sd, for a per-window uptime
comparison.

Usage: uv run python scripts/audit_r8/w7_c_arm_counts_uptime.py
"""

from __future__ import annotations

import glob
import json
import statistics
from collections import defaultdict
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


def timely(h: str, m: dict) -> bool:
    if h == "settle":
        return True
    if m.get("at_h") is not None:
        return bool(m["at_h"]) and (m.get("mid_age_s") is None or m["mid_age_s"] <= 1.0)
    return m.get("lag_s") is not None and m["lag_s"] <= 0.25 + 0.1 * float(h)


def main() -> None:
    man = {}
    for p in sorted(LIVE.glob("manifest_*.json")):
        m = json.loads(p.read_text())
        man[m["run_id"]] = m
    fl = rows("fills")
    dec = rows("decisions")
    ev = rows("events")
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in fl:
        if r.get("kind") == "mark":
            marks[r["id"]][r["h"]] = r
    up = {(e.get("run"), e["slug"]): 1.0 if e["up_won"] else 0.0
          for e in ev if e.get("kind") == "window_result"}
    tests: dict[str, dict] = defaultdict(lambda: {"runs": set(), "W": defaultdict(
        lambda: {"q": 0.0, "s": defaultdict(float), "n": defaultdict(float)})})
    for f in fl:
        if f.get("kind") != "fill" or f.get("ghost") or f.get("t_src") == "ghost":
            continue
        m = man.get(f["run"])
        if m is None:
            continue
        ab = m["params"].get("ab") or []
        test = json.dumps(ab) if ab else "no ab (base only)"
        arm = "B" if ab and int(f["window_start"]) // 300 % 2 == 1 else "A"
        key = (f["run"], f["slug"], arm)
        t = tests[test]
        t["runs"].add(f["run"])
        w = t["W"][key]
        w["q"] += f["qty"]
        for h, mk in marks.get(f["fid"], {}).items():
            if h in ("5", "settle") and timely(h, mk):
                w["s"][h] += f["qty"] * mk["cents"]
                w["n"][h] += f["qty"]
    for test, t in tests.items():
        print(f"TEST {test}: runs {len(t['runs'])}")
        for arm in ("A", "B"):
            ws = [(k, w) for k, w in t["W"].items() if k[2] == arm]
            m5 = [w["s"]["5"] / w["n"]["5"] for _, w in ws if w["n"]["5"] > 0]
            ms = [w["s"]["settle"] / w["n"]["settle"] for _, w in ws if w["n"]["settle"] > 0]
            if len(m5) > 1:
                print(f"  arm {arm}: fill windows {len(ws)}; 5 s mean {statistics.mean(m5):+.2f} "
                      f"sd {statistics.stdev(m5):.2f}; settle windows {len(ms)} mean "
                      f"{statistics.mean(ms):+.2f} sd {statistics.stdev(ms):.2f}")
            else:
                print(f"  arm {arm}: fill windows {len(ws)}")
    # per-window two-sided share
    by_w: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0])
    decs = defaultdict(list)
    for d in dec:
        decs[d["run"]].append(d)
    for rid, ds in decs.items():
        ds.sort(key=lambda d: d["t"])
        for a, b in zip(ds, ds[1:]):
            dt = min(b["t"] - a["t"], 5.0)
            sides = {o[0] for o in (a.get("own") or [])}
            k = (rid, a["slug"])
            by_w[k][1] += dt
            if {"bid", "ask"} <= sides:
                by_w[k][0] += dt
    shares = [v[0] / v[1] for v in by_w.values() if v[1] >= 60]
    print(f"\nper-window two-sided share (windows with >= 60 s live, n={len(shares)}): mean "
          f"{statistics.mean(shares):.3f} sd {statistics.stdev(shares):.3f}")


if __name__ == "__main__":
    main()
