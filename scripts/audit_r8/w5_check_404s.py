"""Analyze all 101 order_lookup_failed (404) events and private WS frames across all live runs."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

LIVE = Path("data/live_us/live")


def main() -> None:
    events = []
    for p in sorted(LIVE.glob("events_*.jsonl")):
        with p.open() as f:
            events.extend(json.loads(ln) for ln in f)

    by_oid: dict[str, list[dict]] = {}
    for e in events:
        oid = e.get("id") or e.get("order")
        if oid:
            by_oid.setdefault(oid, []).append(e)

    lookups = [e for e in events if e.get("kind") == "order_lookup_failed"]
    cats = Counter()
    interesting = []
    for l in lookups:
        oid = l["id"]
        evs = by_oid.get(oid, [])
        kinds = tuple(e["kind"] for e in evs)
        cats[kinds] += 1
        if "late_fill" in kinds or "position_mismatch" in kinds or len(kinds) > 3:
            interesting.append((oid, l["run"], kinds, evs))

    print(f"Total order_lookup_failed: {len(lookups)}")
    for k, v in cats.most_common():
        print(f"  {v:3d}x {k}")

    print("\nInteresting 404 sequences (len>3 or late_fill):")
    for oid, run, kinds, evs in interesting[:15]:
        print(f"  {oid} ({run}): {kinds}")
        for e in evs:
            print("    ", e)

    # Now check raw/venue for E6KM2RTG15PA and see if any other orders appeared in open_orders AFTER order_lookup_failed
    print("\n=== Check if ANY order appeared in GET /v1/orders/open AFTER order_lookup_failed or order_gone ===")
    lookup_t = {l["id"]: l["t"] for l in lookups}
    gone_t = {e["id"]: e["t"] for e in events if e.get("kind") == "order_gone"}
    resurrected = []
    for p in sorted(LIVE.glob("raw/venue_*.jsonl")):
        with p.open() as f:
            for ln in f:
                v = json.loads(ln)
                if v.get("path") == "/v1/orders/open" and v.get("status") == 200 and v.get("resp"):
                    try:
                        orders = json.loads(v["resp"]).get("orders", [])
                    except Exception:
                        continue
                    for o in orders:
                        oid = o.get("id")
                        if oid in lookup_t and v["t"] > lookup_t[oid]:
                            resurrected.append((oid, v["run"], lookup_t[oid], v["t"], o.get("state"), o.get("cumQuantity"), o.get("leavesQuantity")))
    print(f"Orders seen open in /v1/orders/open AFTER 404 lookup: {len(resurrected)}")
    for r in resurrected[:30]:
        print(" ", r)

    # Also check how often `raw/private_*.jsonl` has partial fills or multiple executions per order,
    # or missing cumQuantity, or late arrival after cancel!
    print("\n=== Check raw/private_*.jsonl frame types and partial fills ===")
    priv_types = Counter()
    partial_oids = {}
    for p in sorted(LIVE.glob("raw/private_*.jsonl")):
        with p.open() as f:
            for ln in f:
                row = json.loads(ln)
                try:
                    msg = json.loads(row["raw"])
                except Exception:
                    continue
                for k in msg:
                    if k not in ("requestId", "subscriptionType"):
                        priv_types[k] += 1
                osu = msg.get("orderSubscriptionUpdate")
                if isinstance(osu, dict):
                    ex = osu.get("execution")
                    ord_ = osu.get("order") or (ex.get("order") if isinstance(ex, dict) else None)
                    if isinstance(ord_, dict):
                        oid = ord_.get("id")
                        cum = float(ord_.get("cumQuantity", 0) or 0)
                        qty = float(ord_.get("quantity", 0) or 0)
                        st = ord_.get("state")
                        if 0 < cum < qty or st == "ORDER_STATE_PARTIALLY_FILLED":
                            partial_oids.setdefault(oid, []).append((row["run"], row["t"], st, cum, qty))
    print("Private frame payload keys:", dict(priv_types))
    print(f"Orders with partial fills in private WS: {len(partial_oids)}")
    for oid, lst in list(partial_oids.items())[:10]:
        print(f"  {oid}: {lst}")


if __name__ == "__main__":
    main()
