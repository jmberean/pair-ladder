"""W4-2: Exact breakdown of all 652 raw venue requests in 85164 (vs 81211 / 77893),
reconcile triggers, avoidable requests, and high book_to_decision / limiter_wait diagnostics.
"""

from __future__ import annotations

import json
import statistics
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"


def load_jsonl(path: Path, run_id: str) -> list[dict]:
    out = []
    with path.open() as f:
        for line in f:
            if run_id not in line:
                continue
            r = json.loads(line)
            if r.get("run") == run_id:
                out.append(r)
    return out


def norm_path(path: str) -> str:
    if path.startswith("/v1/order/") and path.endswith("/cancel"):
        return "/v1/order/{id}/cancel"
    if path.startswith("/v1/order/"):
        return "/v1/order/{id}"
    if path.startswith("/v1/market/slug/"):
        return "/v1/market/slug/{slug}"
    return path


def analyze_requests(run_id: str, date: str) -> None:
    print(f"\n==================== REQUESTS: {run_id} ====================")
    venue = load_jsonl(LIVE_DIR / "raw" / f"venue_{date}.jsonl", run_id)
    events = load_jsonl(LIVE_DIR / f"events_{date}.jsonl", run_id)
    priv = load_jsonl(LIVE_DIR / "raw" / f"private_{date}.jsonl", run_id)
    hot = [r for r in load_jsonl(LIVE_DIR / f"hot_{date}.jsonl", run_id) if r.get("kind") == "order"]

    t_start = min(v["send_t"] for v in venue)
    t_end = max(v["t"] for v in venue)
    dur_s = t_end - t_start
    print(f"total raw venue requests: {len(venue)} over {dur_s:.1f} s ({len(venue)/dur_s:.3f} req/s overall)")

    # Breakdown by (method, norm_path, status)
    counts = Counter()
    wire_ms_by_ep = defaultdict(list)
    for v in venue:
        np = norm_path(v["path"])
        counts[(v["method"], np, v.get("status"))] += 1
        wire_ms_by_ep[(v["method"], np)].append(v["ms"])

    for (m, np, st), c in counts.most_common():
        ms_list = sorted(wire_ms_by_ep[(m, np)])
        p50 = ms_list[len(ms_list) // 2]
        p95 = ms_list[int(0.95 * (len(ms_list) - 1))]
        print(f"  {m:4s} {np:28s} status={st}: n={c:4d} ({c/dur_s:.3f}/s) wire_p50={p50:.1f}ms p95={p95:.1f}ms")

    # Classify triggers for GET /v1/orders/open
    # Reconcile passes start with GET /v1/orders/open (except _checks_cleanup and _flatten)
    wins = sorted([e for e in events if e.get("kind") == "window"], key=lambda x: x["t"])
    placed = [e for e in events if e.get("kind") == "placed"]
    canceled = [e for e in events if e.get("kind") == "canceled"]
    cancel_all = [e for e in events if e.get("kind") == "cancel_all"]
    fills = [e for e in events if e.get("kind") == "fill"]
    recon_rereads = [e for e in events if e.get("kind") == "recon_reread"]
    postonly_priv = [e for e in events if e.get("kind") == "postonly_reject" and e.get("source") == "private_ws"]
    stop_ev = next((e for e in events if e.get("kind") == "stop"), None)
    start_ev = next((e for e in events if e.get("kind") == "start"), None)
    vcheck_ev = next((e for e in events if e.get("kind") == "venue_check"), None)

    # Parse private frames for timestamps & contents
    priv_times = []
    for p in priv:
        try:
            msg = json.loads(p["raw"])
        except Exception:
            continue
        is_order = "orderSubscriptionUpdate" in msg
        is_pos = "positionSubscription" in msg
        is_bal = "accountBalanceSubscription" in msg
        state = ""
        oid = ""
        cum = None
        if is_order:
            ex = msg["orderSubscriptionUpdate"].get("execution") or {}
            od = ex.get("order") or {}
            oid = od.get("id", "")
            state = od.get("state", "")
            cum = ex.get("cumQuantity") or od.get("cumQuantity")
        priv_times.append({"t": p["t"], "is_order": is_order, "is_pos": is_pos, "is_bal": is_bal,
                           "oid": oid, "state": state, "cum": cum})

    oo_calls = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/orders/open"]
    pos_calls = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/portfolio/positions"]
    bal_calls = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/account/balances"]
    slug_calls = [v for v in venue if v["method"] == "GET" and v["path"].startswith("/v1/market/slug/")]
    markets_calls = [v for v in venue if v["method"] == "GET" and v["path"] == "/v1/markets"]

    # Check GET /v1/market/slug/{slug} callers: _k vs _settlements
    slug_k = 0
    slug_settle = 0
    for v in slug_calls:
        slug = v["path"].split("/")[-1]
        w = next((x for x in wins if x["slug"] == slug), None)
        if w and w["start"] <= v["send_t"] < w["end"]:
            slug_k += 1
        else:
            slug_settle += 1
    print(f"\nGET /v1/market/slug/{{slug}}: total={len(slug_calls)} -> in-window (_k): {slug_k}, post-window/carryover (_settlements): {slug_settle}")
    print(f"GET /v1/markets (_windows / window_at): total={len(markets_calls)}")

    # Analyze GET /v1/orders/open intervals and triggers
    # Group oo_calls: are any within 0.5s of previous? Check if recon_reread or _checks_cleanup or _windows roll or _flatten
    oo_triggers = Counter()
    oo_empty = 0
    oo_with_orders = 0
    oo_gaps = []
    # Track active quoting period (between first and last placed, or window start/end)
    prev_t = None
    for i, v in enumerate(oo_calls):
        st = v["send_t"]
        dt_prev = (st - prev_t) if prev_t is not None else 999.0
        if prev_t is not None:
            oo_gaps.append(dt_prev)
        prev_t = st
        try:
            resp_orders = json.loads(v["resp"]).get("orders", [])
        except Exception:
            resp_orders = []
        if resp_orders:
            oo_with_orders += 1
        else:
            oo_empty += 1

        # Classify likely trigger
        # 1. Near venue_check?
        if vcheck_ev and abs(st - vcheck_ev["t"]) < 1.0:
            oo_triggers["venue_check_cleanup"] += 1
            continue
        # 2. Near recon_reread?
        if any(0 < st - rr["t"] < 0.3 for rr in recon_rereads):
            oo_triggers["recon_reread"] += 1
            continue
        # 3. Near window roll?
        if any(abs(st - w["t"]) < 0.5 for w in wins):
            oo_triggers["window_roll_or_start"] += 1
            continue
        # 4. Near cancel / cancel_all? (within 1.5s after a cancel ack, since force_reconcile_min_s=1.0)
        had_cancel = any(0 <= st - c["t"] <= 1.2 for c in canceled) or any(0 <= st - ca["t"] <= 1.2 for ca in cancel_all)
        # 5. Near private order frame? (since on_private_frame sets _force_reconcile=True!)
        # Note: if previous oo_call was < 4.5s ago, this was DEFINITELY a forced or urgent reconcile (reconcile_orders_s=5.0)
        had_priv_order = any(0 <= st - p["t"] <= 1.5 and p["is_order"] for p in priv_times)
        had_fill = any(0 <= st - f["t"] <= 0.3 for f in fills)
        if dt_prev >= 4.9:
            oo_triggers["periodic_5s"] += 1
        elif had_fill:
            oo_triggers["urgent_fill"] += 1
        elif had_cancel and had_priv_order:
            oo_triggers["forced_cancel_and_priv_ws"] += 1
        elif had_cancel:
            oo_triggers["forced_cancel_ack"] += 1
        elif had_priv_order:
            oo_triggers["forced_priv_ws_order_frame"] += 1
        else:
            oo_triggers["forced_other_or_post_flatten"] += 1

    print(f"\nGET /v1/orders/open: total={len(oo_calls)}, empty={oo_empty} ({oo_empty/len(oo_calls)*100:.1f}%), non-empty={oo_with_orders}")
    print("  triggers (approximate from event timestamps):")
    for k, cnt in oo_triggers.most_common():
        print(f"    {k:32s}: {cnt}")

    # Check how many times GET /v1/orders/open ran within [1.0, 2.0)s of previous, vs >=4.9s
    bins = Counter()
    for g in oo_gaps:
        if g < 0.5:
            bins["<0.5s"] += 1
        elif g < 1.2:
            bins["0.5-1.2s (1s forced)"] += 1
        elif g < 2.5:
            bins["1.2-2.5s"] += 1
        elif g < 4.8:
            bins["2.5-4.8s"] += 1
        else:
            bins[">=4.8s (5s cadence)"] += 1
    print("  inter-call gaps:", dict(bins))

    # Check private frames vs GET /v1/orders/open: how many private order frames were purely OPEN/NEW or CANCELED?
    priv_states = Counter()
    for p in priv_times:
        if p["is_order"]:
            priv_states[p["state"]] += 1
    print(f"  private WS order frame states: {dict(priv_states)}")

    # Check positions and balances cadence
    pos_gaps = [pos_calls[i]["send_t"] - pos_calls[i-1]["send_t"] for i in range(1, len(pos_calls))]
    bal_gaps = [bal_calls[i]["send_t"] - bal_calls[i-1]["send_t"] for i in range(1, len(bal_calls))]
    print(f"\nGET /v1/portfolio/positions: total={len(pos_calls)}, gaps <55s: {sum(1 for g in pos_gaps if g < 55)}, >=55s: {sum(1 for g in pos_gaps if g >= 55)}")
    print(f"GET /v1/account/balances:    total={len(bal_calls)}, gaps <55s: {sum(1 for g in bal_gaps if g < 55)}, >=55s: {sum(1 for g in bal_gaps if g >= 55)}")

    # Check why positions ran more than ~10 times (in a 10 min run, 60s cadence = 10 + 1 startup + window rolls):
    pos_reasons = Counter()
    for i, v in enumerate(pos_calls):
        st = v["send_t"]
        if start_ev and st < start_ev["t"]:
            pos_reasons["startup_before_loop"] += 1
        elif vcheck_ev and abs(st - vcheck_ev["t"]) < 1.0:
            pos_reasons["venue_check_cleanup"] += 1
        elif any(0 <= st - f["t"] <= 0.3 for f in fills):
            pos_reasons["after_fill"] += 1
        elif any(abs(st - w["t"]) < 0.5 for w in wins):
            pos_reasons["window_roll"] += 1
        elif i > 0 and st - pos_calls[i-1]["send_t"] >= 59.0:
            pos_reasons["periodic_60s"] += 1
        else:
            pos_reasons["rc_changed_drop_or_unknown"] += 1
    print("  positions triggers:", dict(pos_reasons))

    # Diagnostic for 85164: why book_to_decision_ms > 50ms when no GET overlapped, and why limiter_wait_ms > 10ms
    if "85164" in run_id:
        print("\n--- Diagnostics for 85164 ---")
        # Check book_to_decision_ms > 50ms
        placed_by_id = {e["id"]: e for e in placed}
        high_b2d = [h for h in hot if (h.get("book_to_decision_ms") or 0) > 50.0]
        print(f"Orders with book_to_decision_ms > 50ms: {len(high_b2d)} / {len(hot)}")
        for h in high_b2d[:8]:
            e = placed_by_id[h["id"]]
            bt, dt = e["book_t"], e["decision_t"]
            nearby_reqs = [
                f"{v['method']} {norm_path(v['path'])} ({v['send_t']-bt:+.1f}..{v['send_t']+v['ms']/1000-bt:+.1f}ms_rel_bt, {v['ms']:.1f}ms)"
                for v in venue if bt - 0.12 <= v["send_t"] <= dt + 0.01
            ]
            print(f"  {h['id']} b2d={h['book_to_decision_ms']:.1f}ms d2s={h['decision_to_send_ms']:.1f}ms wait={h['limiter_wait_ms']:.1f}ms reqs={nearby_reqs}")

        high_wait = [h for h in hot if (h.get("limiter_wait_ms") or 0) > 10.0]
        print(f"\nOrders with limiter_wait_ms > 10ms: {len(high_wait)} / {len(hot)} (max={max(h['limiter_wait_ms'] for h in hot):.1f}ms)")
        for h in high_wait[:10]:
            e = placed_by_id[h["id"]]
            st = e["send_t"]
            # Count venue requests in [st - 1.5, st]
            prior = [
                (round((v["send_t"] - st)*1000, 1), v["method"], norm_path(v["path"]), v["lane"])
                for v in venue if st - 1.5 <= v["send_t"] <= st + 0.005
            ]
            print(f"  {h['id']} wait={h['limiter_wait_ms']:.1f}ms prior_1.5s_n={len(prior)} last5={prior[-5:]}")


if __name__ == "__main__":
    for rid, dt in [
        ("20261208T150030Z-85164", "2026-12-08"),
        ("20261208T052827Z-81211", "2026-12-08"),
        ("20261208T045750Z-77893", "2026-12-08"),
    ]:
        analyze_requests(rid, dt)
