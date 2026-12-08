"""W5-4: read-after-write lag on freshly created orders (raw venue I/O, all live runs).

For every successful POST /v1/orders (200, order id), find the GET /v1/orders/open reads that
came after it and before the order's own cancel / a fill, and report how often the order was
MISSING from the listing although it was alive (it appears in a later listing, or got a later
fill/cancel). Also GET /v1/order/<id> that returned 404 on an order that was alive afterwards.
Read-only on logs; prints counts and the incident list."""
import glob
import json
from collections import defaultdict

recs = []
for f in sorted(glob.glob("data/live_us/live/raw/venue_*.jsonl")):
    for ln in open(f):
        d = json.loads(ln)
        if d.get("send_t"):
            recs.append(d)
recs.sort(key=lambda d: d["send_t"])

created, cancel_t, lists, lookups = {}, {}, [], []
for d in recs:
    p, m, st, t = d["path"], d["method"], d["status"], d["send_t"]
    if m == "POST" and p == "/v1/orders" and st == 200:
        try:
            oid = json.loads(d["resp"])["id"]
        except Exception:
            continue
        created[oid] = t
    elif m == "POST" and p.endswith("/cancel") and st == 200:
        cancel_t.setdefault(p.split("/")[3], t)
    elif m == "POST" and p == "/v1/orders/open/cancel" and st == 200:
        try:
            for oid in json.loads(d["resp"]).get("canceledOrderIds", []):
                cancel_t.setdefault(oid, t)
        except Exception:
            pass
    elif m == "GET" and p == "/v1/orders/open" and st == 200:
        try:
            ids = {o["id"] for o in json.loads(d["resp"]).get("orders", [])}
        except Exception:
            continue
        lists.append((t, ids))
    elif m == "GET" and p.startswith("/v1/order/") and not p.endswith("cancel"):
        lookups.append((t, p.rsplit("/", 1)[1], st))

last_seen = defaultdict(float)
for t, ids in lists:
    for i in ids:
        last_seen[i] = max(last_seen[i], t)

missing = []   # (oid, read_t - create_t) listing read after create that lacks an order seen later
n_orders_read = 0
for oid, tc in created.items():
    reads = [(t, ids) for t, ids in lists if t > tc and (oid not in cancel_t or t < cancel_t[oid])]
    if not reads:
        continue
    n_orders_read += 1
    seen_later = last_seen.get(oid, 0.0)
    for t, ids in reads:
        if oid not in ids and seen_later > t:       # absent now, present in a LATER listing
            missing.append((oid, round(t - tc, 3)))
            break
print("orders created (200):", len(created), "with >=1 listing read while uncancelled:", n_orders_read)
print("orders absent from an earlier listing but present in a later one:", len(missing))
for m_ in missing:
    print("  ", m_)
bad = []
for t, oid, st in lookups:
    if st == 404 and oid in created and last_seen.get(oid, 0.0) > t:
        bad.append((oid, round(t - created[oid], 3), round(last_seen[oid] - t, 3)))
print("GET /v1/order 404 on an order that a LATER listing still showed resting:", len(bad))
for b in bad:
    print("  ", b, "(id, secs after create, secs until last listing showing it)")
