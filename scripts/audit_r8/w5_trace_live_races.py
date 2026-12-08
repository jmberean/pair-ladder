"""Trace specific live incidents: position_mismatch, late_fill, order_lookup_failed, order_gone, cancel_error, and private WS vs venue REST."""

from __future__ import annotations

import json
from pathlib import Path

LIVE = Path("data/live_us/live")


def load_jsonl(glob_pat: str, run_filter: set[str] | None = None) -> list[dict]:
    out = []
    for p in sorted(LIVE.glob(glob_pat)):
        with p.open() as f:
            for ln in f:
                d = json.loads(ln)
                if run_filter is None or d.get("run") in run_filter:
                    out.append(d)
    return out


def main() -> None:
    events = load_jsonl("events_*.jsonl")
    fills = load_jsonl("fills_*.jsonl")
    raw_venue = load_jsonl("raw/venue_*.jsonl")
    raw_priv = load_jsonl("raw/private_*.jsonl")

    print("=== 1. Check all runs for ledger_balance / position_mismatch / cancel_error / late_fill ===")
    for k in ("cancel_error", "cancel_all_error", "position_mismatch", "position_rest_lag", "late_fill"):
        evs = [e for e in events if e.get("kind") == k]
        print(f"{k}: {len(evs)}")
        for e in evs[:10]:
            print(" ", e)

    print("\n=== 2. Check all order_gone where filled > 0 or state == '' ===")
    gone_filled = [e for e in events if e.get("kind") == "order_gone" and (e.get("filled", 0) > 0 or not e.get("state"))]
    print(f"order_gone with filled>0 or empty state: {len(gone_filled)} / {sum(1 for e in events if e.get('kind')=='order_gone')}")
    for e in gone_filled:
        print(" ", e)

    print("\n=== 3. Trace order_lookup_failed (404s) and whether they were followed by fill or order_gone ===")
    lookups = [e for e in events if e.get("kind") == "order_lookup_failed"]
    by_oid = {}
    for e in events:
        oid = e.get("id") or e.get("order")
        if oid:
            by_oid.setdefault(oid, []).append(e)
    booked_after_404 = []
    for l in lookups:
        oid = l["id"]
        evs = by_oid.get(oid, [])
        kinds = [e["kind"] for e in evs]
        if "fill" in kinds or "position_mismatch" in kinds:
            booked_after_404.append((oid, l["run"], kinds, evs))
    print(f"404s total: {len(lookups)}; 404s with a 'fill' event on same oid: {len(booked_after_404)}")
    for oid, run, kinds, evs in booked_after_404[:20]:
        print(f"  OID {oid} ({run}): {kinds}")
        for e in evs:
            print("    ", e)

    print("\n=== 4. Trace run 20261208T002653Z-51490 (position_mismatch) ===")
    r51490 = [e for e in events if e.get("run") == "20261208T002653Z-51490" and e.get("kind") in (
        "placed", "canceled", "cancel_all", "fill", "order_gone", "order_lookup_failed",
        "recon_reread", "position_mismatch", "kill_switch", "balance_pending", "ledger_balance"
    )]
    for e in r51490:
        if e["t"] > 1796690490 and e["t"] < 1796690600:
            print(" ", e)

    print("\n=== 5. Trace run 20261208T045750Z-77893 late_fill E6KM2RTG15PA ===")
    oid = "E6KM2RTG15PA"
    for e in by_oid.get(oid, []):
        print("  ev:", e)
    for v in raw_venue:
        if oid in json.dumps(v):
            print("  venue:", v)
    for p in raw_priv:
        if oid in p.get("raw", ""):
            print("  priv:", p)

    print("\n=== 6. Check all private frames in raw_priv for terminal states without cumQuantity or postonly rejects ===")
    no_cum_terminal = []
    postonly_priv = []
    for p in raw_priv:
        raw = p.get("raw", "")
        try:
            msg = json.loads(raw)
        except Exception:
            continue
        def walk(o):
            if isinstance(o, dict):
                st = o.get("state")
                if isinstance(st, str) and st.endswith(("FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED")):
                    if "cumQuantity" not in o and "cum_quantity" not in o:
                        no_cum_terminal.append((p["run"], p["t"], o))
                    if st.endswith("REJECTED"):
                        postonly_priv.append((p["run"], p["t"], msg))
                for v in o.values():
                    if isinstance(v, (dict, list)):
                        walk(v)
            elif isinstance(o, list):
                for x in o:
                    if isinstance(x, (dict, list)):
                        walk(x)
        walk(msg)
    print(f"Terminal state in private WS without cumQuantity: {len(no_cum_terminal)}")
    for item in no_cum_terminal[:10]:
        print(" ", item)
    print(f"REJECTED in private WS: {len(postonly_priv)}")
    for item in postonly_priv[:5]:
        print(" ", item)

    print("\n=== 7. Check fills_2026-12-07/08 for any duplicate fids or ghosts or cancel_race ===")
    fids = {}
    for f in fills:
        if f.get("kind") != "fill":
            continue
        fid = f.get("fid")
        fids.setdefault(fid, []).append(f)
    dups = {k: v for k, v in fids.items() if len(v) > 1}
    print(f"Total fill records: {sum(len(v) for v in fids.values())}, duplicate fids: {len(dups)}")
    cancel_races = [v[0] for v in fids.values() if v[0].get("cancel_race")]
    print(f"Fills with cancel_race=True: {len(cancel_races)}")
    for f in cancel_races:
        print(" ", {k: f.get(k) for k in ("run", "t", "fid", "order", "slug", "side", "price", "qty", "t_src")})

    print("\n=== 8. Check for orders in events where canceled -> fill -> canceled or 404 ===")
    # Check if any run had ledger_balance mismatch or unexplained cash
    for e in events:
        if e.get("kind") == "ledger_balance" and e.get("status") == "mismatch":
            print("  LEDGER MISMATCH:", e)
        if e.get("kind") == "kill_switch" and e.get("name") in ("k11_balance", "k9_reconciliation", "k10_fill_busted", "k14_window_loss", "k14_day_loss"):
            print("  KS:", e)


if __name__ == "__main__":
    main()
