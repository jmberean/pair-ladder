"""Deep check of E6FR032G15P2, 20261207T153637Z-2854, partial fills, and 404s."""

from __future__ import annotations

import json
from pathlib import Path

LIVE = Path("data/live_us/live")


def main() -> None:
    events = []
    for p in sorted(LIVE.glob("events_*.jsonl")):
        with p.open() as f:
            events.extend(json.loads(ln) for ln in f)

    raw_priv = []
    for p in sorted(LIVE.glob("raw/private_*.jsonl")):
        with p.open() as f:
            raw_priv.extend(json.loads(ln) for ln in f)

    raw_venue = []
    for p in sorted(LIVE.glob("raw/venue_*.jsonl")):
        with p.open() as f:
            raw_venue.extend(json.loads(ln) for ln in f)

    print("=== A. All private frames & venue logs for E6FR032G15P2 (run 20261208T002653Z-51490) ===")
    for r in raw_priv:
        if r.get("run") == "20261208T002653Z-51490" and (
            "E6FR032G15P2" in r.get("raw", "") or 1796690505 <= r["t"] <= 1796690575
        ):
            print(f"  PRIV t={r['t']:.3f}: {r['raw'][:300]}")
    for v in raw_venue:
        if v.get("run") == "20261208T002653Z-51490" and 1796690508 <= v["t"] <= 1796690575:
            if v.get("path") in ("/v1/orders", "/v1/order/E6FR032G15P2", "/v1/orders/open", "/v1/portfolio/positions", "/v1/orders/open/cancel"):
                print(f"  REST t={v['t']:.3f} {v['method']} {v['path']} {v['status']}: {(v['resp'] or '')[:300]}")

    print("\n=== B. Run 20261207T153637Z-2854 position_mismatch ===")
    for e in events:
        if e.get("run") == "20261207T153637Z-2854" and 1796658380 <= e["t"] <= 1796658430:
            if e.get("kind") not in ("clock", "markout"):
                print(" ", e)

    print("\n=== C. All 6 partial-fill orders in events & private WS ===")
    partial_ids = ["E69MQRS015P7", "E6FKWW1015P7", "E6J0YYFG55PA", "E6K7TQ2015P4", "E6KM6Y4G15P5", "E6KYZRB015P7"]
    for oid in partial_ids:
        print(f"--- {oid} ---")
        for e in events:
            if (e.get("id") == oid or e.get("order") == oid):
                print("  EV:", e)
        for p in raw_priv:
            if oid in p.get("raw", ""):
                msg = json.loads(p["raw"])
                osu = msg.get("orderSubscriptionUpdate", {})
                o = osu.get("order") or (osu.get("execution") or {}).get("order") or {}
                ex = osu.get("execution") or {}
                print(f"  PRIV t={p['t']:.3f}: state={o.get('state')} cum={o.get('cumQuantity')} leaves={o.get('leavesQuantity')} ex_type={ex.get('type')} lastShares={ex.get('lastShares')}")

    print("\n=== D. All 10 ('placed', 'order_lookup_failed', 'order_gone') (no fill) ===")
    by_oid = {}
    for e in events:
        oid = e.get("id") or e.get("order")
        if oid:
            by_oid.setdefault(oid, []).append(e)
    for oid, evs in by_oid.items():
        if tuple(e["kind"] for e in evs) == ("placed", "order_lookup_failed", "order_gone"):
            print(f"  {oid} ({evs[0]['run']}):")
            for e in evs:
                print("   ", e)
            for p in raw_priv:
                if oid in p.get("raw", ""):
                    msg = json.loads(p["raw"])
                    osu = msg.get("orderSubscriptionUpdate", {})
                    o = osu.get("order") or (osu.get("execution") or {}).get("order") or {}
                    ex = osu.get("execution") or {}
                    print(f"    PRIV t={p['t']:.3f}: state={o.get('state')} cum={o.get('cumQuantity')} ex_type={ex.get('type')} text={ex.get('text')}")


if __name__ == "__main__":
    main()
