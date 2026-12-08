"""Check live logs for window roll orders, cash/ledger drift, and exit/flatten/GTD edge cases."""

from __future__ import annotations

import json
from pathlib import Path

LIVE = Path("data/live_us/live")


def main() -> None:
    events = []
    for p in sorted(LIVE.glob("events_*.jsonl")):
        with p.open() as f:
            events.extend(json.loads(ln) for ln in f)

    print("=== 1. cancel_all on 'window rolled' ===")
    for e in events:
        if e.get("kind") == "cancel_all" and "roll" in str(e.get("why", "")):
            print(" ", e)

    print("\n=== 2. Check all ledger_balance events and summary ledger_cash_diff ===")
    for e in events:
        if e.get("kind") in ("ledger_balance", "balance_pending", "settled_carryover", "carryover_position"):
            if e.get("status") not in ("anchored", "pending", "ok") or e.get("kind") != "ledger_balance":
                print(" ", e)

    print("\n=== 3. Check 20261207T172759Z-18009 and 20261208T002653Z-51490 ledger vs venue cash ===")
    from ledger.store import Ledger
    led = Ledger(Path("data/live_us/ledger"), "live_us")
    rows = led.rows()
    by_slug = {}
    for r in rows:
        s = r.get("market_slug")
        if s:
            by_slug.setdefault(s, []).append(r)
    for s, rs in by_slug.items():
        types = [r["type"] for r in rs]
        fills = [r for r in rs if r["type"] == "fill"]
        setts = [r for r in rs if r["type"] == "settlement"]
        for st in setts:
            if st.get("position_mismatch"):
                print(f"  SETTLEMENT MISMATCH {s}:", st)
        if any(r.get("fee_mismatch") for r in fills):
            print(f"  FEE MISMATCH {s}:", fills)
        # Check if any fill had rebate > 0
        for f in fills:
            if float(f.get("rebate_usd", 0)) > 0:
                print(f"  REBATE BOOKED in ledger: seq={f['seq']} slug={s} fee={f['fee_usd']} rebate={f['rebate_usd']} theta={f['fee_theta']}")

    # Check latest balance row vs expected_cash
    bals = [r for r in rows if r["type"] == "balance"]
    print(f"\nLedger expected_cash = {led.expected_cash()}, last balance row = {bals[-1] if bals else None}")
    # Compare first balance row to expected_cash at that time
    if bals:
        first_bal = float(bals[0]["balance_usd"])
        # Sum cash_usd before first_bal
        exp_at_first = sum(float(r["cash_usd"]) for r in rows if r["seq"] < bals[0]["seq"] and "cash_usd" in r)
        print(f"First balance row seq={bals[0]['seq']}: venue={first_bal}, ledger_cash_before={exp_at_first}, diff={first_bal - exp_at_first:.6f}")
        print(f"Last balance row seq={bals[-1]['seq']}: venue={bals[-1]['balance_usd']}, ledger_expected_cash={led.expected_cash()}, venue-ledger={float(bals[-1]['balance_usd']) - float(led.expected_cash()):.6f}")


if __name__ == "__main__":
    main()
