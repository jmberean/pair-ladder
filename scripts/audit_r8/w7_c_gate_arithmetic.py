# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: how much data each gate needs, from the observed dispersion of the live pilot.

Inputs are measured here, not copied from notes:
  - per-fill (per-contract) sd of the settle and 5 s markouts over all non-ghost fills;
  - per-window sd of the window's contract-weighted markouts (the cluster sd that cluster-t uses);
  - contracts and fill windows per live hour in the collected runs.
For a target standard error se, the contracts needed are (sd_fill / se)^2 when fills are the noise
and the fill windows needed are (sd_window / se)^2 when the window is the noise. The window count
that matters is the larger of the two when fills are not independent within a window, so both are
printed. Gate thresholds are from docs/plan_v2.md section 12 and strategy/live/kpi.py.

Usage: uv run python scripts/audit_r8/w7_c_gate_arithmetic.py
"""

from __future__ import annotations

import glob
import json
import math
import statistics
from collections import defaultdict
from pathlib import Path

from scipy import stats as sps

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
    fl = rows("fills")
    ev = rows("events")
    man = [json.loads(p.read_text()) for p in sorted(LIVE.glob("manifest_*.json"))]
    up = {(e.get("run"), e["slug"]): 1.0 if e["up_won"] else 0.0
          for e in ev if e.get("kind") == "window_result"}
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in fl:
        if r.get("kind") == "mark":
            marks[r["id"]][r["h"]] = r
    fills = [r for r in fl if r.get("kind") == "fill" and not (r.get("ghost") or r.get("t_src") == "ghost")]
    per_fill: dict[str, list[tuple[float, float]]] = {"5": [], "settle": []}
    win: dict[tuple, dict] = defaultdict(lambda: {"q": 0.0, "s": defaultdict(float), "n": defaultdict(float)})
    for f in fills:
        key = (f["run"], f["slug"])
        win[key]["q"] += f["qty"]
        for h, m in marks.get(f["fid"], {}).items():
            if h in per_fill and timely(h, m):
                per_fill[h].append((m["cents"], f["qty"]))
            if timely(h, m):
                win[key]["s"][h] += f["qty"] * m["cents"]
                win[key]["n"][h] += f["qty"]
    total_contracts = sum(f["qty"] for f in fills)
    live_s = 0.0
    for m in man:
        s = [e["t"] for e in ev if e.get("run") == m["run_id"] and e.get("kind") in ("start", "stop")]
        if len(s) == 2:
            live_s += s[1] - s[0]
    print(f"non-ghost fills {len(fills)}, contracts {total_contracts:.0f}, live time "
          f"{live_s / 3600:.2f} h over {len(man)} manifests")
    print(f"contracts per live hour {total_contracts / (live_s / 3600):.1f}; fill windows "
          f"{len(win)}; fills per live hour {len(fills) / (live_s / 3600):.1f}")
    sd_f = {}
    for h, xs in per_fill.items():
        n = sum(w for _, w in xs)
        mu = sum(c * w for c, w in xs) / n
        var = sum(w * (c - mu) ** 2 for c, w in xs) / n
        sd_f[h] = math.sqrt(var)
        print(f"per-contract {h} markout: n fills {len(xs)} contracts {n:.0f} mean {mu:+.2f} c "
              f"per-contract sd {sd_f[h]:.2f} c")
    sd_w = {}
    for h in ("5", "settle"):
        ms = [w["s"][h] / w["n"][h] for w in win.values() if w["n"][h] > 0]
        sd_w[h] = statistics.stdev(ms)
        print(f"per-window {h} markout: windows {len(ms)} sd {sd_w[h]:.2f} c (cluster sd)")
    print("\nSE target -> contracts needed (per-contract sd) | fill windows needed (window sd)")
    z = sps.norm.ppf(0.975)
    for label, h, se in [
        ("P5.net LB > -0.1 at +0.2c (SE 0.153)", "settle", 0.2 / z + 0.1 / z),
        ("E2 Go: LB >= 0.2 at point 0.5 (SE 0.153)", "settle", 0.3 / z),
        ("P5.mk5 detect 0.3c, one-sample SE 0.15", "5", 0.15),
        ("kill 8 / E9: 0.5c vs census, SE 0.25", "5", 0.25),
    ]:
        c_need = (sd_f[h] / se) ** 2
        w_need = (sd_w[h] / se) ** 2
        print(f"  {label}: SE {se:.3f}c -> {c_need:,.0f} contracts | {w_need:,.0f} fill windows")
    print("\nArm comparison, two arms with equal allocation, alpha 0.05 two-sided, power 0.8:")
    za, zb = z, sps.norm.ppf(0.8)
    for label, h, d in [
        ("candidate (a) 5 s gap 1.9c", "5", 1.9),
        ("candidate (a) settle 9c (as reported; likely inflated)", "settle", 9.0),
        ("settle 3c (half the reported 5 s lift, roughly)", "settle", 3.0),
        ("candidates (b) to (e) 5 s, 0.5c", "5", 0.5),
        ("candidates (b) to (e) settle, 1.0c", "settle", 1.0),
    ]:
        per_arm_w = 2 * ((za + zb) * sd_w[h] / d) ** 2
        per_arm_c = 2 * ((za + zb) * sd_f[h] / d) ** 2
        print(f"  {label}: fill windows per arm {per_arm_w:,.0f}; contracts per arm {per_arm_c:,.0f}")


if __name__ == "__main__":
    main()
