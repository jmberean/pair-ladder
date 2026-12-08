# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: per-window inputs for the power arithmetic, from the collected live runs.

Clusters are windows (slugs). For each window with at least one valid (non-ghost, timely) fill it
computes the contract-weighted mean markout at 5 s, 30 s, 60 s and settlement, and the window's
contracts and settled net P&L per contract. It reports the spread of those per-window means across
windows (the sigma the cluster-t interval uses), the share of settled windows that had any fill,
and the arm split of fill windows (arm from the window start, as strategy/live/params.py does, which
the window events confirm; the kpi rows are off by one).

Usage: uv run python scripts/audit_r8/w7_c_power_inputs.py
"""

from __future__ import annotations

import glob
import json
import statistics
from collections import defaultdict
from pathlib import Path

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")
HZ = 300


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
    fl = rows("fills")
    ev = rows("events")
    kp = rows("kpi")
    man = {}
    for p in sorted(LIVE.glob("manifest_*.json")):
        m = json.loads(p.read_text())
        man[m["run_id"]] = m
    up = {(e.get("run"), e["slug"]): 1.0 if e["up_won"] else 0.0
          for e in ev if e.get("kind") == "window_result"}
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in fl:
        if r.get("kind") == "mark":
            marks[r["id"]][r["h"]] = r
    fills = [r for r in fl if r.get("kind") == "fill" and not (r.get("ghost") or r.get("t_src") == "ghost")]
    # window-level sums
    W: dict[tuple, dict] = {}
    for f in fills:
        key = (f["run"], f["slug"])
        w = W.setdefault(key, {"q": 0.0, "arm": None, "sum": defaultdict(float),
                               "n": defaultdict(float), "pnl": 0.0, "start": f["window_start"]})
        w["q"] += f["qty"]
        for h, m in marks.get(f["fid"], {}).items():
            if timely(h, m):
                w["sum"][h] += f["qty"] * m["cents"]
                w["n"][h] += f["qty"]
        o = up.get(key)
        if o is not None:
            w["pnl"] += f["qty"] * ((o - f["price"]) if f["side"] == "bid" else (f["price"] - o))
        mf = man.get(f["run"], {}).get("params", {})
        ab = mf.get("ab") or []
        w["arm"] = ("B" if ab and int(f["window_start"]) // HZ % 2 == 1 else "A")
    settled = {(r.get("run"), r["slug"]) for r in kp if r.get("kind") == "window"}
    print(f"settled windows (kpi rows): {len(settled)}; windows with >=1 non-ghost fill: {len(W)}; "
          f"share {len(W) / len(settled):.3f}")
    sds = {}
    for h in ("5", "30", "60", "settle"):
        means = [w["sum"][h] / w["n"][h] for w in W.values() if w["n"][h] > 0]
        if len(means) >= 2:
            sds[h] = statistics.stdev(means)
            print(f"  per-window {h:>6} s markout: windows {len(means)}  mean "
                  f"{statistics.mean(means):+.2f} c  sd {sds[h]:.2f} c")
    # per-window net per contract for fill windows
    net = [100 * w["pnl"] / w["q"] for w in W.values() if w["pnl"] is not None and w["q"] > 0]
    print(f"  per-window net per contract (c): windows {len(net)} mean "
          f"{statistics.mean(net):+.2f} sd {statistics.stdev(net):.2f}")
    qs = [w["q"] for w in W.values()]
    print(f"  contracts per fill window: mean {statistics.mean(qs):.2f} median "
          f"{statistics.median(qs):.1f} max {max(qs):.0f}")
    for arm in ("A", "B"):
        ws = [w for w in W.values() if w["arm"] == arm]
        m5 = [w["sum"]["5"] / w["n"]["5"] for w in ws if w["n"]["5"] > 0]
        ms = [w["sum"]["settle"] / w["n"]["settle"] for w in ws if w["n"]["settle"] > 0]
        print(f"  arm {arm} fill windows {len(ws)}: 5 s mean {statistics.mean(m5):+.2f} sd "
              f"{statistics.stdev(m5):.2f}; settle mean {statistics.mean(ms):+.2f} sd "
              f"{statistics.stdev(ms):.2f}" if len(ms) > 1 else f"  arm {arm}: {len(ws)} windows")


if __name__ == "__main__":
    main()
