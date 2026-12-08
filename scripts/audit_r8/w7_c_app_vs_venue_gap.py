# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: where the app's window P&L and the venue cash change disagree, run by run.

For each collected run with start/stop events, compares per window: the kpi window row net_usd
(the app's number), the settled P&L rebuilt from that run's fills (qty x (outcome - price), as
window_result does), and the ledger's cash rows for the same window (fill cash by type 'fill' and
settlement payouts by type 'settlement', both written with window_start/window_end). Prints the
run totals against the venue cash change so the source of any gap is visible.

Usage: uv run python scripts/audit_r8/w7_c_app_vs_venue_gap.py [RUN_ID ...]
"""

from __future__ import annotations

import glob
import json
import sys
from collections import defaultdict
from pathlib import Path

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")
LEDGER = Path("/Users/john/Workspace/pair-ladder/data/live_us/ledger/live_us.jsonl")


def rows(prefix: str) -> list[dict]:
    out = []
    for p in sorted(glob.glob(str(LIVE / f"{prefix}_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    return out


def main(runs: list[str]) -> None:
    events = rows("events")
    fills = rows("fills")
    kp = rows("kpi")
    ledger = []
    for line in open(LEDGER, encoding="utf-8"):
        try:
            ledger.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    for rid in runs:
        ev = [e for e in events if e.get("run") == rid]
        starts = [e for e in ev if e.get("kind") == "start"]
        stops = [e for e in ev if e.get("kind") == "stop"]
        if not starts or not stops:
            print(rid, "no start/stop")
            continue
        t0, t1 = starts[0]["t"], stops[-1]["t"]
        venue = stops[-1]["cash"] - starts[0]["cash"]
        up = {e["slug"]: 1.0 if e["up_won"] else 0.0 for e in ev if e.get("kind") == "window_result"}
        fl = [f for f in fills if f.get("run") == rid and f.get("kind") == "fill"]
        rebuilt: dict[str, float] = defaultdict(float)
        for f in fl:
            if f["slug"] in up:
                o = up[f["slug"]]
                rebuilt[f["slug"]] += f["qty"] * ((o - f["price"]) if f["side"] == "bid" else (f["price"] - o))
        kw = {r["slug"]: r for r in kp if r.get("run") == rid and r.get("kind") == "window"}
        led_w: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for r in ledger:
            ts = float(r.get("local_ts", 0))
            if not (t0 <= ts <= t1) or r.get("cash_usd") in (None, ""):
                continue
            slug = r.get("market_slug")
            led_w[slug][r.get("type", "?")] += float(r["cash_usd"])
        print(f"\nRUN {rid} venue cash change {venue:+.4f}  app kpi sum "
              f"{sum(float(r.get('net_usd', 0)) for r in kw.values()):+.4f}")
        slugs = sorted(set(rebuilt) | set(kw) | set(led_w))
        for s in slugs:
            k = kw.get(s, {})
            lw = led_w.get(s, {})
            print(f"  {s[-14:]:>14} kpi_net {float(k.get('net_usd', 0)) if k else float('nan'):+.4f} "
                  f"fills_rebuilt {rebuilt.get(s, 0.0):+.4f} up_won {up.get(s)} "
                  f"ledger {dict((kk, round(vv, 4)) for kk, vv in lw.items())} "
                  f"fills {sum(1 for f in fl if f['slug'] == s)} "
                  f"ghost {sum(1 for f in fl if f['slug'] == s and f.get('ghost'))}")
        print(f"  window_result events {sum(1 for e in ev if e.get('kind') == 'window_result')}")


if __name__ == "__main__":
    ids = sys.argv[1:] or ["20261208T045750Z-77893", "20261208T052827Z-81211",
                           "20261208T033852Z-68280", "20261208T042707Z-73487"]
    main(ids)
