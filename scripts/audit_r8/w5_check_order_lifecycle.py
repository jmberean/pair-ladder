"""Check all 101 404s timing vs placed/canceled and private WS terminal frame ordering."""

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

    placed_t = {e["id"]: e["t"] for e in events if e.get("kind") == "placed"}
    canceled_t = {}
    for e in events:
        if e.get("kind") == "canceled":
            canceled_t.setdefault(e["id"], e["t"])

    ages_from_place = []
    ages_from_cancel = []
    for e in events:
        if e.get("kind") == "order_lookup_failed":
            oid = e["id"]
            if oid in placed_t:
                ages_from_place.append(e["t"] - placed_t[oid])
            if oid in canceled_t:
                ages_from_cancel.append(e["t"] - canceled_t[oid])

    print(f"404 count: {len(ages_from_place)}")
    print(f"Age from placed_t: min={min(ages_from_place):.3f}s median={sorted(ages_from_place)[len(ages_from_place)//2]:.3f}s max={max(ages_from_place):.3f}s")
    if ages_from_cancel:
        print(f"404s that also had canceled ({len(ages_from_cancel)}): age from cancel min={min(ages_from_cancel):.3f}s max={max(ages_from_cancel):.3f}s")

    # Check private WS frames per order: any cumQuantity increase AFTER a terminal state?
    by_oid = {}
    for p in sorted(LIVE.glob("raw/private_*.jsonl")):
        with p.open() as f:
            for ln in f:
                row = json.loads(ln)
                msg = json.loads(row["raw"])
                osu = msg.get("orderSubscriptionUpdate")
                if not isinstance(osu, dict):
                    continue
                ex = osu.get("execution") or {}
                o = osu.get("order") or ex.get("order") or {}
                oid = o.get("id")
                if oid:
                    by_oid.setdefault(oid, []).append((row["t"], o.get("state"), o.get("cumQuantity"), ex.get("type")))

    term_then_more = []
    for oid, frames in by_oid.items():
        saw_term_cum = None
        for t, st, cum, et in frames:
            c = float(cum) if cum is not None else None
            if saw_term_cum is not None and c is not None and c > saw_term_cum:
                term_then_more.append((oid, frames))
                break
            if isinstance(st, str) and st.endswith(("FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED")):
                saw_term_cum = c if saw_term_cum is None else max(saw_term_cum, c or 0.0)
    print(f"Orders where cum increased after terminal state in private WS: {len(term_then_more)}")
    for item in term_then_more[:10]:
        print(" ", item)

    # Check if any cancel_acked orders had a 404 or fill
    cancel_then_fill = [
        (oid, [x for x in frames if x[2] and float(x[2]) > 0])
        for oid, frames in by_oid.items()
        if any(x[1] == "ORDER_STATE_CANCELED" for x in frames)
        and any(x[2] is not None and float(x[2]) > 0 for x in frames)
    ]
    print(f"Orders in private WS with BOTH CANCELED and cum>0: {len(cancel_then_fill)}")
    for oid, fs in cancel_then_fill:
        print(" ", oid, fs)


if __name__ == "__main__":
    main()
