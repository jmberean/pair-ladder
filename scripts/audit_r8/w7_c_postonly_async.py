# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: post-only crosses the private feed reported as REJECTED, against the events the app logged.

A post-only create that crosses the book can answer HTTP 200 and then be rejected on the private
order feed ("Order may participate but not initiate in the market", ORD_REJECT_REASON_EXCHANGE_OPTION).
This script walks every private frame of the live runs for order objects in state REJECTED,
counts distinct order ids per run, and compares with the postonly_reject events and the placed
events of the same run. It also reads HEAD to see whether the async handler (app.py _async_postonly)
is committed.

Usage: uv run python scripts/audit_r8/w7_c_postonly_async.py
"""

from __future__ import annotations

import glob
import json
import subprocess
from collections import defaultdict
from pathlib import Path

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")
REPO = "/Users/john/Workspace/pair-ladder"


def walk(o, acc: set) -> None:
    if isinstance(o, dict):
        x = o.get("order")
        if isinstance(x, dict) and str(x.get("state", "")).endswith("REJECTED"):
            acc.add((str(x.get("id")), str(o.get("text") or x.get("text") or "")[:80]))
        for v in o.values():
            walk(v, acc)
    elif isinstance(o, list):
        for v in o:
            walk(v, acc)


def main() -> None:
    priv: dict[str, set] = defaultdict(set)
    for p in sorted(glob.glob(str(LIVE / "raw" / "private_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                r = json.loads(line)
                obj = json.loads(r.get("raw", ""))
            except (json.JSONDecodeError, TypeError):
                continue
            acc: set = set()
            walk(obj, acc)
            for a in acc:
                priv[r.get("run")].add(a)
    events: dict[str, list[dict]] = defaultdict(list)
    for p in sorted(glob.glob(str(LIVE / "events_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            events[r.get("run")].append(r)
    tot_async = tot_logged = tot_placed = 0
    print(f"{'run':22} {'async_REJECTED':>14} {'logged_postonly':>15} {'placed':>7} {'share':>7}")
    for rid in sorted(k for k in events if k):
        if not (LIVE / f"manifest_{rid}.json").exists():
            continue
        ids = {a[0] for a in priv.get(rid, set())}
        logged = sum(1 for e in events[rid] if e.get("kind") == "postonly_reject")
        placed = sum(1 for e in events[rid] if e.get("kind") == "placed")
        tot_async += len(ids)
        tot_logged += logged
        tot_placed += placed
        share = len(ids) / placed if placed else float("nan")
        print(f"{rid:22} {len(ids):>14} {logged:>15} {placed:>7} {share:>7.3f}")
    print(f"TOTAL live: async REJECTED orders {tot_async}, logged post-only events {tot_logged}, "
          f"placed {tot_placed} -> {tot_async / tot_placed:.3f} of creates")
    head = subprocess.run(["git", "-C", REPO, "show", "HEAD:strategy/live/app.py"],
                          capture_output=True, text=True, check=False).stdout
    print(f"HEAD app.py mentions of async_postonly: {head.count('async_postonly')}; working tree: "
          f"{open(REPO + '/strategy/live/app.py', encoding='utf-8').read().count('async_postonly')}")


if __name__ == "__main__":
    main()
