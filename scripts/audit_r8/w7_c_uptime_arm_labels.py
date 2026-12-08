# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: quoting uptime with two-sided coverage, and the A/B label written on kpi window rows.

Uptime. The app's "quoting" key is set when any non-exit order of the window is resting
(strategy/live/app.py:2619-2650), so one resting side counts. This script splits the same decision
clock (each row holds until the next, dt capped at 5 s as in pilot_report) into: two-sided (both a
bid and an ask resting, from the row's `own` list), one-sided, and no order, per run and pooled.

Arm labels. The arm of a window is B on odd window indices (start // horizon) when `ab` is set
(strategy/live/params.py:263-271). The kpi window row takes self._arm at write time, which is
after the next window has started (app.py:2897 at settle + 20 s), so its label should equal the
arm of the window AFTER it. The script checks both.

Usage: uv run python scripts/audit_r8/w7_c_uptime_arm_labels.py
"""

from __future__ import annotations

import glob
import json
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


def arm(start: float, horizon: int, ab: list) -> str:
    return "B" if ab and int(start) // horizon % 2 == 1 else "A"


def main() -> None:
    dec_all = rows("decisions")
    kp_all = rows("kpi")
    manifests = {}
    for p in sorted(LIVE.glob("manifest_*.json")):
        m = json.loads(p.read_text())
        manifests[m["run_id"]] = m
    pooled: Counter = Counter()
    per_run = []
    for rid, m in manifests.items():
        params = m.get("params", {})
        hz = params.get("horizon", "5m")
        horizon = int(hz[:-1]) * {"s": 1, "m": 60, "h": 3600}[hz[-1]]
        ab = params.get("ab") or []
        dec = sorted((r for r in dec_all if r.get("run") == rid), key=lambda r: r["t"])
        if len(dec) < 2:
            continue
        c: Counter = Counter()
        for a, b in zip(dec, dec[1:]):
            dt = min(b["t"] - a["t"], 5.0)
            sides = {o[0] for o in (a.get("own") or [])}
            if {"bid", "ask"} <= sides:
                c["two_sided"] += dt
            elif sides:
                c["one_sided"] += dt
            else:
                c["none"] += dt
            c["live"] += dt
        pooled.update(c)
        per_run.append((rid, c))
        print(f"{rid}: live {c['live']:6.1f} s  two-sided {c['two_sided']:6.1f} "
              f"({c['two_sided'] / c['live']:.3f})  one-sided {c['one_sided']:6.1f}  "
              f"none {c['none']:6.1f}")
    if pooled["live"]:
        print(f"POOLED over {len(per_run)} runs: live {pooled['live']:.0f} s; two-sided "
              f"{pooled['two_sided']:.0f} s = {pooled['two_sided'] / pooled['live']:.3f}; "
              f"one-sided {pooled['one_sided'] / pooled['live']:.3f}; none "
              f"{pooled['none'] / pooled['live']:.3f}")
    print("\nARM LABELS on kpi window rows (kpi label vs arm of this window and of the next)")
    tot = Counter()
    for r in kp_all:
        if r.get("kind") != "window":
            continue
        m = manifests.get(r.get("run"))
        if not m:
            continue
        params = m.get("params", {})
        hz = params.get("horizon", "5m")
        horizon = int(hz[:-1]) * {"s": 1, "m": 60, "h": 3600}[hz[-1]]
        ab = params.get("ab") or []
        mine = arm(r["start"], horizon, ab)
        nxt = arm(r["start"] + horizon, horizon, ab)
        tot["rows"] += 1
        tot["label==this window"] += r.get("ab_arm") == mine
        tot["label==next window"] += r.get("ab_arm") == nxt
        tot["ab configured"] += bool(ab)
    print(dict(tot))


if __name__ == "__main__":
    main()
