"""W5: private-WS cumQuantity per order vs fills the app booked (fills_*.jsonl), all live runs.

Read-only on logs. For each order id seen in raw/private_*.jsonl, take the highest cumQuantity
any frame showed, and compare with the sum of booked non-ghost fill quantities for that order.
Also reports commissions the venue says it collected (commissionNotionalTotalCollected) per
liquidity, as evidence for fee booking. Prints counts; any difference is listed."""
import glob
import json
from collections import defaultdict
from pathlib import Path

LIVE = Path("data/live_us/live")
maxcum, state, comm, runs = {}, {}, defaultdict(float), {}


def walk(o):
    if isinstance(o, dict):
        if isinstance(o.get("id"), str) and "cumQuantity" in o and "state" in o:
            yield o
        for v in o.values():
            yield from walk(v)
    elif isinstance(o, list):
        for v in o:
            yield from walk(v)


for f in sorted(glob.glob(str(LIVE / "raw/private_*.jsonl"))):
    for ln in open(f):
        d = json.loads(ln)
        if d.get("kind") != "frame":
            continue
        try:
            msg = json.loads(d["raw"])
        except Exception:
            continue
        for o in walk(msg):
            oid = o["id"]
            c = float(o.get("cumQuantity") or 0)
            if c >= maxcum.get(oid, -1):
                maxcum[oid] = c
                state[oid] = o["state"]
                try:
                    comm[oid] = float((o.get("commissionNotionalTotalCollected") or {}).get("value") or 0)
                except Exception:
                    pass
            runs.setdefault(oid, d.get("run"))

booked = defaultdict(float)
for f in sorted(glob.glob(str(LIVE / "fills_*.jsonl"))):
    for ln in open(f):
        d = json.loads(ln)
        if d.get("kind") == "fill" and not d.get("ghost"):
            booked[d["order"]] += d["qty"]

filled = {o for o, c in maxcum.items() if c > 1e-9}
print("orders with private cum>0:", len(filled), " orders with booked fills:", len(booked))
miss = [(o, maxcum[o], booked.get(o, 0.0), runs[o]) for o in filled if abs(maxcum[o] - booked.get(o, 0.0)) > 1e-6]
extra = [(o, booked[o]) for o in booked if o not in maxcum]
print("cum != booked:", len(miss))
for m in miss:
    print("  ", m)
print("booked orders never seen on private WS:", len(extra), extra[:10])
print("commission collected on filled orders: total", round(sum(comm[o] for o in filled), 4),
      "n nonzero", sum(1 for o in filled if comm[o] > 0))
