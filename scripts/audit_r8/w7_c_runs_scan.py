# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7 cross-run scan of the 14 collected live runs (data/live_us/runs/live/*).

For each run it re-derives, from the raw run files only:
  1. the A/B arm of every settled window (strategy/live/params.py arm rule) against the arm
     written on the kpi window row and on the window event (ab_arm label check);
  2. the P&L three ways: venue cash change (start/stop events), ledger cash rows inside the run's
     time span, and the ledger sum over the whole file minus the start's expected cash (the
     number scripts/pilot_report.py prints as "ledger");
  3. post-only counts: HTTP 4xx crosses, private-frame crosses, rejected events flagged as
     post-only candidates, and the report.json values;
  4. ghost fills, decision gaps over 5 s, and decision rows that say quoting while the decision
     reason names a pause (halt, band, blocked side).

Usage: uv run python scripts/audit_r8/w7_c_runs_scan.py
"""

from __future__ import annotations

import glob
import json
from collections import Counter
from pathlib import Path

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")
LEDGER = Path("/Users/john/Workspace/pair-ladder/data/live_us/ledger/live_us.jsonl")
RUNS = LIVE.parent / "runs" / "live"


def rows_of(prefix: str) -> list[dict]:
    out = []
    for p in sorted(glob.glob(str(LIVE / f"{prefix}_*.jsonl"))):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError:
                    pass
    return out


def arm_of(start: float, horizon_s: int, ab: list) -> str:
    if ab and int(start) // horizon_s % 2 == 1:
        return "B"
    return "A"


def main() -> None:
    ledger = []
    for line in open(LEDGER, encoding="utf-8"):
        try:
            ledger.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    cash = [r for r in ledger if r.get("cash_usd") not in (None, "")]
    # all event, fill, decision, kpi rows, grouped by run id
    by_run: dict[str, dict[str, list[dict]]] = {}
    for prefix in ("events", "fills", "decisions", "kpi"):
        for r in rows_of(prefix):
            rid = r.get("run")
            if rid:
                by_run.setdefault(rid, {}).setdefault(prefix, []).append(r)
    venue_rows = []
    for p in sorted(glob.glob(str(LIVE / "raw" / "venue_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                venue_rows.append(json.loads(line))
            except json.JSONDecodeError:
                pass
    venue_by_run: dict[str, list[dict]] = {}
    for r in venue_rows:
        venue_by_run.setdefault(r.get("run"), []).append(r)

    print(f"{'run':22} {'arm_rows':>8} {'kpi_mis':>7} {'evt_mis':>7} {'venue':>7} {'led_in':>8} "
          f"{'led_cum':>8} {'pr_led':>8} {'ghost':>5} {'gap5':>4} {'q_pause':>7} {'po_http':>7} "
          f"{'po_priv':>7} {'rej':>4} {'cand':>4}")
    for run_dir in sorted(RUNS.iterdir()):
        rid = run_dir.name
        man_p = LIVE / f"manifest_{rid}.json"
        if not man_p.exists():
            continue
        man = json.loads(man_p.read_text())
        params = man.get("params", {})
        horizon = int(params.get("horizon", "5m")[:-1]) * {"s": 1, "m": 60, "h": 3600}[
            params.get("horizon", "5m")[-1]]
        ab = params.get("ab") or []
        ev = by_run.get(rid, {}).get("events", [])
        kp = by_run.get(rid, {}).get("kpi", [])
        dec = sorted(by_run.get(rid, {}).get("decisions", []), key=lambda r: r["t"])
        fl = by_run.get(rid, {}).get("fills", [])
        starts = [e for e in ev if e.get("kind") == "start"]
        stops = [e for e in ev if e.get("kind") == "stop"]
        if not starts or not stops:
            print(f"{rid:22} no start/stop event")
            continue
        t0, t1 = starts[0]["t"], stops[-1]["t"]
        venue_delta = round(stops[-1]["cash"] - starts[0]["cash"], 4)
        # 1. arm labels
        wins_ev = {e["slug"]: e for e in ev if e.get("kind") == "window"}
        kp_w = [r for r in kp if r.get("kind") == "window"]
        arm_rows = len(kp_w)
        kpi_mis = sum(1 for r in kp_w if r.get("ab_arm") != arm_of(r["start"], horizon, ab))
        evt_mis = sum(1 for s, e in wins_ev.items()
                      if e.get("ab_arm") != arm_of(e["start"], horizon, ab))
        # 2. ledger
        led_in = sum(float(r["cash_usd"]) for r in cash if t0 <= float(r.get("local_ts", 0)) <= t1)
        led_cum = sum(float(r["cash_usd"]) for r in cash)
        pr_ledger = led_cum - float(man["start"].get("ledger_expected_cash", 0.0))
        # 3. post-only and rejects
        vr = venue_by_run.get(rid, [])
        po_http = sum(1 for r in vr if r.get("method") == "POST" and r.get("path") == "/v1/orders"
                      and (r.get("status") or 0) >= 400
                      and (r.get("body") or {}).get("participateDontInitiate"))
        po_priv = sum(1 for e in ev if e.get("kind") == "postonly_reject"
                      and e.get("source") == "private_ws")
        rej = sum(1 for e in ev if e.get("kind") == "rejected")
        cand = sum(1 for e in ev if e.get("kind") == "rejected" and e.get("post_only_candidate"))
        # 4. ghosts and decision timing
        ghost = sum(1 for f in fl if f.get("kind") == "fill" and (f.get("ghost") or
                                                                  f.get("t_src") == "ghost"))
        gap5 = sum(1 for a, b in zip(dec, dec[1:]) if b["t"] - a["t"] > 5.0)
        q_pause = sum(1 for d in dec if d.get("quoting") and (d.get("halt") or
                      (d.get("reason") and not str(d.get("reason")).startswith("quot"))))
        print(f"{rid:22} {arm_rows:>8} {kpi_mis:>7} {evt_mis:>7} {venue_delta:>7.2f} "
              f"{led_in:>8.2f} {led_cum:>8.2f} {pr_ledger:>8.2f} {ghost:>5} {gap5:>4} "
              f"{q_pause:>7} {po_http:>7} {po_priv:>7} {rej:>4} {cand:>4}")
        rep_p = RUNS / rid / "report.json"
        if rep_p.exists():
            rep = json.loads(rep_p.read_text())
            pl = rep.get("pnl", {})
            print(f"{'':22} report.json: ledger_delta {pl.get('ledger_delta_usd')} venue "
                  f"{pl.get('venue_delta_usd')} app {pl.get('app_window_net_usd')} "
                  f"postonly_total {rep.get('postonly_text_match', {}).get('total')} "
                  f"orders.postonly {rep.get('orders', {}).get('postonly_rejected')}")
    print("\nquoting=true rows whose decision carries a halt or non-quoting reason are counted as "
          "quoting time (app.py:2650 overrides the key while an order rests).")


if __name__ == "__main__":
    main()
