"""W4-5: Deep checks on manifest parity (85164 vs 81211 vs 77893), exact causes of
positions (35) and balances (26) reads in 85164, empty orders/open ticks,
and exact cancel-race timing relative to book_to_decision_ms.
"""

from __future__ import annotations

import json
import statistics
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"


def diff_manifests() -> None:
    print("==================== MANIFEST PARAMS DIFF ====================")
    m85 = json.loads((LIVE_DIR / "manifest_20261208T150030Z-85164.json").read_text())["params"]
    for rid in ("20261208T052827Z-81211", "20261208T045750Z-77893"):
        mo = json.loads((LIVE_DIR / f"manifest_{rid}.json").read_text())["params"]
        diffs = {k: (mo.get(k), m85.get(k)) for k in sorted(set(mo) | set(m85)) if mo.get(k) != m85.get(k)}
        print(f"85164 vs {rid}: {diffs}")


def inspect_85164_positions_balances_and_oo() -> None:
    print("\n==================== 85164 POSITIONS / BALANCES / EMPTY OO ====================")
    run_id = "20261208T150030Z-85164"
    venue = [json.loads(l) for l in (LIVE_DIR / "raw" / "venue_2026-12-08.jsonl").open() if run_id in l]
    events = [json.loads(l) for l in (LIVE_DIR / "events_2026-12-08.jsonl").open() if run_id in l]
    fills = [json.loads(l) for l in (LIVE_DIR / "fills_2026-12-08.jsonl").open() if run_id in l and json.loads(l).get("kind") == "fill"]

    oo = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/orders/open"]
    pos = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/portfolio/positions"]
    bal = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/account/balances"]

    # Check how many GET /v1/orders/open happened when NO tracked order was open
    # Tracked orders: placed ack_t -> (canceled ack_t or fill t or cancel_all t)
    placed = [e for e in events if e["kind"] == "placed"]
    canceled = {e["id"]: e for e in events if e["kind"] == "canceled"}
    fill_by_oid = {f["order"]: f for f in fills}
    cancel_alls = [e for e in events if e["kind"] == "cancel_all"]

    # Approximate open intervals [placed.ack_t, term_t]
    intervals = []
    for p in placed:
        oid = p["id"]
        t0 = p["ack_t"]
        t1 = None
        if oid in canceled:
            t1 = canceled[oid]["t"]
        elif oid in fill_by_oid:
            t1 = fill_by_oid[oid]["t_detect"]
        else:
            # Find next cancel_all or end
            ca = [x["t"] for x in cancel_alls if x["t"] > t0]
            t1 = ca[0] if ca else 1e12
        intervals.append((t0, t1, oid))

    # For each oo call, check if any order was active just before it, or became terminal within 2s before it
    oo_active = 0
    oo_only_recent_cancel = 0
    oo_idle = 0
    for v in oo:
        st = v["send_t"]
        resp_orders = json.loads(v["resp"]).get("orders", [])
        active = any(t0 <= st <= t1 for t0, t1, _ in intervals)
        recent_term = any(t1 < st <= t1 + 1.5 for _, t1, _ in intervals)
        if active or resp_orders:
            oo_active += 1
        elif recent_term:
            oo_only_recent_cancel += 1
        else:
            oo_idle += 1
    print(f"GET /v1/orders/open (n={len(oo)}): active_or_nonempty={oo_active}, within_1.5s_of_term_empty={oo_only_recent_cancel}, pure_idle_empty={oo_idle}")

    # Inspect the 7 extra positions calls (not startup/venue_check/window_roll/periodic_60s/fill)
    print(f"\nGET /v1/portfolio/positions (n={len(pos)}):")
    last_pos_t = None
    for i, v in enumerate(pos):
        st = v["send_t"]
        dt = st - last_pos_t if last_pos_t is not None else 999
        last_pos_t = st
        near_fill = [f["order"] for f in fills if abs(st - f["t_detect"]) < 1.5]
        near_ev = [(e["kind"], round(st - e["t"], 2)) for e in events if e["kind"] in ("window", "venue_check", "flatten", "recon_reread", "balance_reserves_classified", "start") and abs(st - e["t"]) < 1.5]
        if not near_fill and not near_ev and dt < 58.0:
            # Find nearby venue calls
            near_v = [(round(x["send_t"] - st, 2), x["method"], x["path"]) for x in venue if abs(x["send_t"] - st) < 0.5]
            print(f"  pos#{i} st={st:.3f} dt_prev={dt:.2f}s near_v={near_v}")

    # Inspect balances calls (n=26): why > 6 periodic?
    print(f"\nGET /v1/account/balances (n={len(bal)}):")
    bal_reasons = defaultdict(int)
    last_b = None
    for i, v in enumerate(bal):
        st = v["send_t"]
        dt = st - last_b if last_b is not None else 999
        last_b = st
        if i == 0:
            bal_reasons["startup"] += 1
        elif any(abs(st - p["send_t"]) < 0.3 for p in pos):
            bal_reasons["paired_with_positions_call"] += 1
        elif dt >= 59.0:
            bal_reasons["periodic_60s"] += 1
        else:
            bal_reasons["cashm_pending_without_positions"] += 1
    print("  balances breakdown:", dict(bal_reasons))


def cancel_races_all() -> None:
    print("\n==================== CANCEL RACES ACROSS 85164 / 81211 / 77893 ====================")
    for date, rid in [
        ("2026-12-08", "20261208T150030Z-85164"),
        ("2026-12-08", "20261208T052827Z-81211"),
        ("2026-12-08", "20261208T045750Z-77893"),
    ]:
        fills_raw = [json.loads(l) for l in (LIVE_DIR / f"fills_{date}.jsonl").open() if rid in l]
        fills = {}
        marks = defaultdict(dict)
        for r in fills_raw:
            if r.get("kind") == "fill":
                fills[r["fid"]] = r
            elif r.get("kind") == "mark":
                marks[r["id"]][str(r["h"])] = r["cents"]
        venue = [json.loads(l) for l in (LIVE_DIR / "raw" / f"venue_{date}.jsonl").open() if rid in l]
        vc_map = {}
        for v in venue:
            if v["method"] == "POST" and v["path"].endswith("/cancel"):
                vc_map[v["path"].split("/")[3]] = v

        races = [f for f in fills.values() if f.get("cancel_race")]
        in_flight = []
        pre_send = []
        for f in races:
            vc = vc_map.get(f["order"])
            dt_ms = (f["t"] - vc["send_t"]) * 1000.0 if vc else None
            mk5 = marks[f["fid"]].get("5")
            st = marks[f["fid"]].get("settle")
            if dt_ms is not None and dt_ms >= 0:
                in_flight.append((dt_ms, mk5, st))
            else:
                pre_send.append((dt_ms, mk5, st))
        print(f"{rid}: races={len(races)}/{len(fills)} | in_flight(fill>=cancel_send)={len(in_flight)} {[round(x[0],1) for x in in_flight]} "
              f"mk5={[x[1] for x in in_flight]} | pre_send={len(pre_send)} {[round(x[0],1) if x[0] is not None else 'ca' for x in pre_send]}")


if __name__ == "__main__":
    diff_manifests()
    inspect_85164_positions_balances_and_oo()
    cancel_races_all()
