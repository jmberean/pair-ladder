# ruff: noqa: E501
"""RFQ room C1/C3 pilot: do BTC-5m-leg RFQ events precede BTC 5m book moves? (15 min of log)"""
import glob
import json

import numpy as np

from recorder.store import Store

f = sorted(glob.glob("data/us/rfq/ws_*.jsonl"))[-1]
created, closed, legs = [], [], {}
with open(f) as fh:
    for line in fh:
        r = json.loads(line)
        if "raw" not in r:
            continue
        e = json.loads(r["raw"]).get("rfqEvent") or {}
        if c := e.get("rfqCreated"):
            q = c.get("rfq", {})
            for leg in q.get("comboLegs") or ([{"symbol": q.get("symbol"), "side": "SIDE_BUY"}] if q.get("symbol") else []):
                if leg["symbol"].startswith("cpc-btc-updown-5m"):
                    legs[q["id"]] = (leg["symbol"], leg["side"])
                    created.append((r["t"], leg["symbol"], 1 if leg["side"] == "SIDE_BUY" else -1))
        if c := e.get("rfqClosed"):
            q = c.get("rfq", c)
            i = q.get("id") or q.get("rfqId")
            if i in legs:
                closed.append((r["t"], *legs[i]))
t0, t1 = min(x[0] for x in created), max(x[0] for x in created)
print(f"BTC 5m leg RFQs created {len(created)}, closed {len(closed)}, over {(t1-t0)/60:.1f} min")
books = Store("data", "btc-5m", venue="us").scan("books", int(t0) - 600, int(t1) + 600).select("slug", "recv_ms", "best_bid", "best_ask").collect().drop_nulls()
series = {}
for (s,), g in books.group_by("slug"):
    g = g.sort("recv_ms")
    series[s] = (g["recv_ms"].to_numpy() / 1000, ((g["best_bid"] + g["best_ask"]) / 2).to_numpy())
def mid(s, t):
    if s not in series:
        return None
    ts, m = series[s]
    j = np.searchsorted(ts, t, side="right") - 1
    return m[j] if j >= 0 else None
rng = np.random.default_rng(0)
def moves(events, h, signed):
    out = []
    for t, s, *sd in events:
        a, b = mid(s, t), mid(s, t + h)
        if a is not None and b is not None:
            out.append((b - a) * (sd[0] if signed and sd and isinstance(sd[0], int) else 1) * 100)
    return np.array(out)
def rand_like(events):
    return [(t + rng.uniform(-120, 120), s, *rest) for t, s, *rest in events]
for h in (0.5, 2.0, 30.0):
    ev = moves(created, h, True)
    base = np.concatenate([moves(rand_like(created), h, True) for _ in range(20)])
    print(f"C1 created, signed mid move in the leg's direction +{h:g}s: {ev.mean():+.2f}c (n {len(ev)}) vs random times {base.mean():+.2f}c; |move| {np.abs(ev).mean():.2f} vs {np.abs(base).mean():.2f}")
for h in (0.5, 2.0):
    ev = np.abs(moves(closed, h, False))
    base = np.abs(np.concatenate([moves(rand_like(closed), h, False) for _ in range(20)]))
    print(f"C3 closed, |mid move| +{h:g}s: {ev.mean():.2f}c (n {len(ev)}) vs random {base.mean():.2f}c")
