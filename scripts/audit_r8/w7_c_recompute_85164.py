# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7 independent recomputation of the headline KPIs of one live run, from raw run files.

Reads only data/live_us/live/*.jsonl (events, fills, decisions, kpi, raw/venue, ledger) and the
manifest/summary. Does not import strategy/live or scripts/pilot_report.py: the formulas are
re-derived here so the comparison with report.json is real.

Usage: uv run python scripts/audit_r8/w7_c_recompute_85164.py [RUN_ID]
"""

from __future__ import annotations

import glob
import json
import math
import statistics
import sys
from collections import defaultdict
from pathlib import Path

from scipy import stats as sps

LIVE = Path("/Users/john/Workspace/pair-ladder/data/live_us/live")
LEDGER = Path("/Users/john/Workspace/pair-ladder/data/live_us/ledger/live_us.jsonl")
REPORT_JSON = LIVE.parent / "runs" / "live" / "{run}" / "report.json"
RUN = sys.argv[1] if len(sys.argv) > 1 else "20261208T150030Z-85164"


def jsonl_glob(prefix: str, run: str | None = None) -> list[dict]:
    out: list[dict] = []
    for p in sorted(glob.glob(str(LIVE / f"{prefix}_*.jsonl"))):
        with open(p, encoding="utf-8") as f:
            for line in f:
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if run is None or r.get("run") == run:
                    out.append(r)
    return out


def cluster_t(clusters: dict[str, tuple[float, float]], alpha: float = 0.05):
    """Ratio sum(num)/sum(den) with a CR1 cluster-robust delta-method SE and t(G-1) quantile.

    clusters: window -> (num, den). Returns (theta, lo, hi, G)."""
    G = len(clusters)
    S = sum(d for _, d in clusters.values())
    if G < 2 or S <= 0:
        return None, None, None, G
    N = sum(n for n, _ in clusters.values())
    theta = N / S
    ss = sum((n - theta * d) ** 2 for n, d in clusters.values())
    se = math.sqrt(G / (G - 1) * ss) / S
    half = sps.t.ppf(1 - alpha / 2, G - 1) * se
    return theta, theta - half, theta + half, G


def fmt(x, nd=3):
    return "-" if x is None else f"{x:.{nd}f}"


def main() -> None:
    man = json.loads((LIVE / f"manifest_{RUN}.json").read_text())
    summ = json.loads((LIVE / f"summary_{RUN}.json").read_text())
    ev = jsonl_glob("events", RUN)
    fl = jsonl_glob("fills", RUN)
    dec = sorted(jsonl_glob("decisions", RUN), key=lambda r: r["t"])
    kp = jsonl_glob("kpi", RUN)
    print(f"RUN {RUN}")

    # ---- fills and marks ------------------------------------------------------------
    fills = [r for r in fl if r.get("kind") == "fill"]
    marks: dict[str, dict[str, dict]] = defaultdict(dict)
    for r in fl:
        if r.get("kind") == "mark":
            marks[r["id"]][r["h"]] = r
    ghosts = [f for f in fills if f.get("ghost") or f.get("t_src") == "ghost"]
    real = [f for f in fills if f not in ghosts]
    print(f"fills {len(fills)} (ghost {len(ghosts)}), contracts {sum(f['qty'] for f in real):.1f}")

    def timely(h: str, m: dict) -> bool:
        if h == "settle":
            return True
        if m.get("at_h") is not None:
            return bool(m["at_h"]) and (m.get("mid_age_s") is None or m["mid_age_s"] <= 1.0)
        return m.get("lag_s") is not None and m["lag_s"] <= 0.25 + 0.1 * float(h)

    dropped: dict[str, int] = defaultdict(int)
    valid: dict[str, dict[str, float]] = {}
    for f in real:
        keep = {}
        for h, m in marks.get(f["fid"], {}).items():
            if timely(h, m):
                keep[h] = m["cents"]
            else:
                dropped[h] += 1
        valid[f["fid"]] = keep

    # window outcomes from window_result events (and the kpi window rows for cross-check)
    up = {e["slug"]: 1.0 if e["up_won"] else 0.0 for e in ev if e.get("kind") == "window_result"}

    # ---- markouts with cluster-t intervals (windows with a valid mark only) ----------
    print("\nMARKOUTS (c per contract, + favourable; cluster-t 95%)")
    for h in ["1", "5", "30", "60", "settle"]:
        clus: dict[str, list[float]] = defaultdict(lambda: [0.0, 0.0])
        n = 0
        for f in real:
            if h in valid[f["fid"]]:
                c = valid[f["fid"]][h]
                clus[f["slug"]][0] += f["qty"] * c
                clus[f["slug"]][1] += f["qty"]
                n += 1
        th, lo, hi, G = cluster_t({k: (v[0], v[1]) for k, v in clus.items()})
        print(f"  {h:>6}: {fmt(th)} [{fmt(lo)}, {fmt(hi)}] windows={G} fills={n}")
    print(f"  marks dropped as late by horizon: {dict(dropped) or 'none'}")
    no30 = [f["fid"] + "@" + f["slug"][-9:] + f" t_to_close={f.get('t_to_close')}"
            for f in real if "30" not in valid[f["fid"]]]
    print(f"  fills with no valid 30 s mark: {len(no30)} {no30}")

    # ---- per-window settled P&L from fills (independent of the app's cash path) -----
    print("\nPER-WINDOW SETTLED P&L FROM FILLS (USD) vs window_result and kpi window rows")
    pw: dict[str, float] = defaultdict(float)
    pc: dict[str, float] = defaultdict(float)
    for f in real:
        o = up.get(f["slug"])
        if o is None:
            continue
        pnl = f["qty"] * ((o - f["price"]) if f["side"] == "bid" else (f["price"] - o))
        if f.get("exit"):
            pnl -= f.get("fee_gross_est", 0.0)  # taker fee would be here; none on maker fills
        pw[f["slug"]] += pnl
        pc[f["slug"]] += f["qty"]
    kpw = {r["slug"]: r for r in kp if r.get("kind") == "window"}
    res_pnl = {e["slug"]: e["pnl"] for e in ev if e.get("kind") == "window_result"}
    total = 0.0
    for slug in sorted(pw):
        total += pw[slug]
        k = kpw.get(slug, {})
        print(f"  {slug}: from fills {pw[slug]:+.4f} USD on {pc[slug]:.1f} contracts; "
              f"window_result {res_pnl.get(slug)}; kpi net_usd {k.get('net_usd')} "
              f"contracts {k.get('contracts')} ab_arm(kpi row) {k.get('ab_arm')}")
    print(f"  total from fills {total:+.4f} USD")
    print(f"  app window net (report) {sum(float(r.get('net_usd', 0)) for r in kpw.values()):+.4f}")

    # ---- per-contract net with cluster-t (all settled windows count as clusters) ------
    clus_net = {
        s: (round(float(r.get("net_usd", 0.0)) * 100, 9), float(r.get("contracts", 0.0)))
        for s, r in kpw.items()
    }
    th, lo, hi, G = cluster_t(clus_net)
    print(f"  net per contract (c), kpi rows, cluster-t: {fmt(th)} [{fmt(lo)}, {fmt(hi)}] "
          f"G={G}")
    th2, lo2, hi2, G2 = cluster_t({s: (pw[s] * 100, pc[s]) for s in pw})
    print(f"  net per contract (c), rebuilt from fills, cluster-t over fill windows: "
          f"{fmt(th2)} [{fmt(lo2)}, {fmt(hi2)}] G={G2}")

    # ---- P&L three ways -----------------------------------------------------------------
    start_t = next(e["t"] for e in ev if e.get("kind") == "start")
    stop_t = next(e["t"] for e in ev if e.get("kind") == "stop")
    cash_start = next(e["cash"] for e in ev if e.get("kind") == "start")
    cash_stop = next(e["cash"] for e in ev if e.get("kind") == "stop")
    led = []
    for line in open(LEDGER, encoding="utf-8"):
        try:
            led.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    cash_rows = [r for r in led if r.get("cash_usd") not in (None, "")]
    in_run = sum(float(r["cash_usd"]) for r in cash_rows
                 if start_t <= float(r.get("local_ts", 0)) <= stop_t)
    upto_now = sum(float(r["cash_usd"]) for r in cash_rows)
    after_run = sum(float(r["cash_usd"]) for r in cash_rows if float(r.get("local_ts", 0)) > stop_t)
    print("\nP&L THREE WAYS")
    print(f"  venue balance (start event cash -> stop event cash): {cash_stop - cash_start:+.4f}"
          f"  (summary venue_delta_usd {summ.get('venue_delta_usd')})")
    print(f"  ledger rows with local_ts inside the run: {in_run:+.4f}")
    print(f"  ledger sum over whole file (what pilot_report uses as ledger delta): "
          f"{upto_now:+.4f} minus expected start cash {man['start'].get('ledger_expected_cash')}"
          f" = {upto_now - float(man['start'].get('ledger_expected_cash', 0)):+.4f}")
    print(f"  ledger cash rows written after this run's stop: {after_run:+.4f} "
          f"({sum(1 for r in cash_rows if float(r.get('local_ts', 0)) > stop_t)} rows)")
    print(f"  app fills-based net: {total:+.4f}")

    # ---- uptime from decision rows -------------------------------------------------------
    capped = {}
    uncapped = {}
    for a, b in zip(dec, dec[1:]):
        dt = b["t"] - a["t"]
        key = a["key"]
        capped[key] = capped.get(key, 0.0) + min(dt, 5.0)
        uncapped[key] = uncapped.get(key, 0.0) + dt
    live_c = sum(capped.values())
    live_u = sum(uncapped.values())
    print("\nUPTIME (decision rows)")
    print(f"  quoting {capped.get('quoting', 0):.1f} s of {live_c:.1f} s (capped 5 s, as "
          f"pilot_report) -> {capped.get('quoting', 0) / live_c:.4f}")
    print(f"  quoting {uncapped.get('quoting', 0):.1f} s of {live_u:.1f} s (no cap) -> "
          f"{uncapped.get('quoting', 0) / live_u:.4f}")
    span = dec[-1]["t"] - dec[0]["t"]
    print(f"  decision span {span:.1f} s; run start->first decision "
          f"{dec[0]['t'] - start_t:.1f} s and last decision->stop {stop_t - dec[-1]['t']:.1f} s "
          f"are outside uptime")
    qrows = sum(1 for r in dec if r["quoting"])
    print(f"  decision rows {len(dec)}, rows with quoting=true {qrows}")
    kpi_qs = sum(float(r.get("quote_s", 0)) for r in kpw.values())
    print(f"  kpi window rows quote_s sum {kpi_qs:.2f} s (window-level clock, not the decision "
          f"clock)")

    # ---- ack latency from raw venue rows -----------------------------------------------
    venue: list[dict] = []
    for p in sorted(glob.glob(str(LIVE / "raw" / "venue_*.jsonl"))):
        for line in open(p, encoding="utf-8"):
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("run") == RUN:
                venue.append(r)
    acks = [r["ms"] for r in venue if r.get("method") == "POST" and r.get("path") == "/v1/orders"
            and r.get("status") is not None and r["status"] < 400]
    creates = [r for r in venue if r.get("method") == "POST" and r.get("path") == "/v1/orders"]
    chk = [r for r in creates if (r.get("body") or {}).get("goodTillTime") and
           (r.get("body") or {}).get("price", {}).get("value") == "0.01"]
    srt = sorted(acks)

    def pct(p: float) -> float:
        k = (len(srt) - 1) * p
        lo_, hi_ = math.floor(k), math.ceil(k)
        return srt[lo_] + (srt[hi_] - srt[lo_]) * (k - lo_)

    print("\nACK LATENCY (POST /v1/orders, status < 400, raw 'ms')")
    print(f"  n {len(acks)} p50 {pct(0.5):.1f} p95 {pct(0.95):.1f} p99 {pct(0.99):.1f} "
          f"(report: 161, 64.0, 81.6, 106.8)")
    print(f"  creates in raw log {len(creates)}; of these, the good-till-date check order at "
          f"price 0.01: {len(chk)}; placed events {sum(1 for e in ev if e.get('kind') == 'placed')}")

    # ---- rejects and post-only -----------------------------------------------------------
    po = [e for e in ev if e.get("kind") == "postonly_reject"]
    rj = [e for e in ev if e.get("kind") == "rejected"]
    print("\nREJECTS")
    print(f"  postonly_reject events {len(po)} (sources {sorted({e.get('source') for e in po})}); "
          f"rejected events {len(rj)}; ghost fills {len(ghosts)}")
    print(f"  report.json attempts/postonly: "
          f"{json.loads(REPORT_JSON.format(run=RUN).read_text()).get('orders') if REPORT_JSON.exists() else 'n/a'}")


if __name__ == "__main__":
    main()
