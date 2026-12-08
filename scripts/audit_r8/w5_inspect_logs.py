"""Inspect all live logs in data/live_us/live and data/live_us/ledger/live_us.jsonl for W5 audit."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

ROOT = Path("data/live_us")
LIVE = ROOT / "live"


def main() -> None:
    summaries = sorted(LIVE.glob("summary_*.json"))
    print(f"=== SUMMARIES ({len(summaries)}) ===")
    for p in summaries:
        d = json.loads(p.read_text())
        st = d.get("stats", {})
        print(
            f"{d.get('run_id')} | exit={d.get('exit_reason')!r} | err={d.get('error')!r} "
            f"| fills={d.get('fills')} | cash0={d.get('cash_start')} -> cash_end={d.get('cash_end')} "
            f"| v_delta={d.get('venue_delta_usd')} | app_net={d.get('app_window_net_usd')} "
            f"| ledger={d.get('ledger_cash_status')}({d.get('ledger_cash_diff')}) "
            f"| shutdown_open={d.get('shutdown_open_orders')} "
            f"| mism={st.get('mismatches')} busts={st.get('busts')} kill_trips={st.get('kill_trips')} "
            f"stage_err={st.get('stage_errors')}"
        )

    print("\n=== INTERESTING EVENTS ACROSS ALL LIVE RUNS ===")
    interesting_kinds = {
        "position_mismatch",
        "position_rest_lag",
        "late_fill",
        "order_lookup_failed",
        "order_gone",
        "fill_busted",
        "bust_ledger_manual",
        "kill_switch",
        "ledger_error",
        "ledger_balance",
        "balance_pending",
        "start_position_mismatch",
        "start_unbooked_activities",
        "carryover_position",
        "settled_carryover",
        "placed_without_id",
        "cancel_error",
        "cancel_all_error",
        "shutdown_reconcile_failed",
        "open_after_shutdown",
        "unknown_state",
        "crash",
        "stage_error",
        "task_died",
        "watchdog",
        "recon_reread",
        "balance_reserves_classified",
        "postonly_reject",
        "rejected",
    }
    counts = Counter()
    examples: dict[str, list[dict]] = {}
    for p in sorted(LIVE.glob("events_*.jsonl")):
        with p.open() as f:
            for ln in f:
                ev = json.loads(ln)
                k = ev.get("kind")
                counts[k] += 1
                if k in interesting_kinds:
                    examples.setdefault(k, []).append(ev)

    for k, cnt in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {k}: {cnt}")

    for k in sorted(interesting_kinds):
        evs = examples.get(k, [])
        if not evs:
            continue
        print(f"\n--- {k} (total {len(evs)}) ---")
        for ev in evs[:15]:
            print(" ", json.dumps(ev))
        if len(evs) > 15:
            print(f"  ... ({len(evs) - 15} more; showing last 5) ...")
            for ev in evs[-5:]:
                print(" ", json.dumps(ev))

    print("\n=== LEDGER LIVE_US.JSONL ===")
    ledger_path = ROOT / "ledger" / "live_us.jsonl"
    if ledger_path.exists():
        rows = [json.loads(ln) for ln in ledger_path.open()]
        types = Counter(r.get("type") for r in rows)
        print(f"Total rows: {len(rows)}, types: {dict(types)}")
        from ledger.store import Ledger
        led = Ledger(ROOT / "ledger", "live_us")
        print("Expected cash:", led.expected_cash())
        print("Open positions in ledger:", led.positions())
        for r in rows:
            if r.get("type") == "fill" and r.get("fee_mismatch"):
                print("  fee_mismatch fill:", r)
            if r.get("type") == "fill" and r.get("liquidity") == "taker":
                print("  taker fill:", {k: r.get(k) for k in (
                    "seq", "venue_fill_id", "market_slug", "price", "qty",
                    "fee_theta", "fee_expected_usd", "fee_venue_usd", "fee_usd",
                    "rebate_usd", "trade_cash_usd", "cash_usd")})
            if r.get("type") == "settlement" and r.get("position_mismatch"):
                print("  settlement position_mismatch:", r)
            if r.get("type") in ("bust", "settlement_correction", "cash"):
                print(f"  {r.get('type')}:", r)


if __name__ == "__main__":
    main()
