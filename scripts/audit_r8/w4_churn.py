"""W4-2b & W4-3: Cancel/replace churn, requote triggers, GTD refreshes, cancel races,
CancelLaneLimiter simulation, and avoidable REST requests on 85164 vs 81211 / 77893.
"""

from __future__ import annotations

import json
import math
import statistics
from bisect import bisect_left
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


def pctls(xs: list[float]) -> dict:
    v = sorted(x for x in xs if x is not None and not math.isnan(x))
    n = len(v)
    if not n:
        return {"n": 0}
    out = {"n": n, "min": round(v[0], 3), "max": round(v[-1], 3), "mean": round(statistics.fmean(v), 3)}
    for q in (0.10, 0.25, 0.50, 0.75, 0.90, 0.95):
        k = (n - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        out[f"p{int(q*100)}"] = round(v[lo] + (v[hi] - v[lo]) * (k - lo), 3)
    return out


def load_fills_with_marks(date: str, run_id: str) -> list[dict]:
    fills = {}
    marks = defaultdict(dict)
    for r in load_jsonl(LIVE_DIR / f"fills_{date}.jsonl", run_id):
        if r.get("kind") == "fill":
            fills[r["fid"]] = r
        elif r.get("kind") == "mark":
            marks[r["id"]][str(r["h"])] = r["cents"]
    out = []
    for fid, f in fills.items():
        m = dict(f.get("marks") or {})
        m.update(marks.get(fid, {}))
        f["marks_joined"] = m
        out.append(f)
    return out


def analyze_churn(run_id: str, date: str) -> None:
    print(f"\n==================== CHURN & RACES: {run_id} ====================")
    events = load_jsonl(LIVE_DIR / f"events_{date}.jsonl", run_id)
    decisions = load_jsonl(LIVE_DIR / f"decisions_{date}.jsonl", run_id)
    fills = load_fills_with_marks(date, run_id)
    venue = load_jsonl(LIVE_DIR / "raw" / f"venue_{date}.jsonl", run_id)
    priv = load_jsonl(LIVE_DIR / "raw" / f"private_{date}.jsonl", run_id)
    manifest = json.loads((LIVE_DIR / f"manifest_{run_id}.json").read_text())
    params = manifest["params"]
    theta = params.get("theta", 1.5)

    placed = {e["id"]: e for e in events if e.get("kind") == "placed"}
    canceled = {e["id"]: e for e in events if e.get("kind") == "canceled"}
    cancel_alls = [e for e in events if e.get("kind") == "cancel_all"]

    lifetimes_s = []
    requote_lifetimes_s = []
    lt_1s_reasons = Counter()
    cancel_reasons = Counter()
    requote_causes = Counter()
    requote_lt1s_causes = Counter()
    requote_driver = Counter()

    dec_ts = [d["t"] for d in decisions]

    def post_act_dec(t: float) -> dict | None:
        idx = bisect_left(dec_ts, t)
        if idx < len(decisions) and dec_ts[idx] - t <= 0.6:
            return decisions[idx]
        if idx > 0 and t - dec_ts[idx - 1] <= 0.6:
            return decisions[idx - 1]
        return None

    for oid, c in canceled.items():
        why = c.get("why", "unknown")
        cancel_reasons[why] += 1
        p = placed.get(oid)
        if not p:
            continue
        life_from_ack = c["send_t"] - p["ack_t"]
        lifetimes_s.append(life_from_ack)
        if why == "requote":
            requote_lifetimes_s.append(life_from_ack)
        if life_from_ack < 1.0:
            lt_1s_reasons[why] += 1

        if why == "requote":
            dp = post_act_dec(p["decision_t"] or p["send_t"])
            dc = post_act_dec(c["send_t"])
            if dc is None:
                requote_causes["no_dec_near_cancel"] += 1
                continue
            p_fair = dc.get("p_fair")
            r = dc.get("r")
            h = dc.get("h")
            p_at_quote = dp.get("p_fair") if dp else None
            want_px = None
            for w_side, w_px, _ in dc.get("wants") or []:
                if w_side == p["side"]:
                    want_px = w_px
                    break
            if want_px is None:
                cause = "want_none"
            else:
                drift = abs(p_fair - p_at_quote) if (p_fair is not None and p_at_quote is not None) else 0.0
                theta_h = (theta * h) if h is not None else 999.0
                drift_hit = drift > theta_h
                safe = True
                if r is not None and h is not None:
                    if p["side"] == "bid":
                        safe = p["price"] <= r - h / 2 + 1e-9
                    else:
                        safe = p["price"] >= r + h / 2 - 1e-9
                if not safe and drift_hit:
                    cause = "both_wrong_r_and_theta_h"
                elif not safe:
                    cause = "wrong_side_of_r_only"
                elif drift_hit:
                    cause = "theta_h_fair_drift_only"
                else:
                    cause = "other_dec_lagged"
            requote_causes[cause] += 1
            if life_from_ack < 1.0:
                requote_lt1s_causes[cause] += 1
            # Check whether mid moved vs spot_prop (p_fair - p_model) moved
            if dp is not None:
                vb_p = (dp.get("venue") or {}).get("bid")
                va_p = (dp.get("venue") or {}).get("ask")
                vb_c = (dc.get("venue") or {}).get("bid")
                va_c = (dc.get("venue") or {}).get("ask")
                mid_p = (vb_p + va_p) / 2 if (vb_p is not None and va_p is not None) else None
                mid_c = (vb_c + va_c) / 2 if (vb_c is not None and va_c is not None) else None
                d_mid_c = abs(mid_c - mid_p) * 100 if (mid_c is not None and mid_p is not None) else None
                prop_c = abs((dc.get("p_fair") or 0) - (dc.get("p_model") or 0)) * 100
                if d_mid_c is not None:
                    if d_mid_c >= 0.99:
                        requote_driver["book_mid_moved_>=1c"] += 1
                    elif d_mid_c >= 0.49:
                        requote_driver["book_mid_moved_0.5c"] += 1
                    else:
                        requote_driver["book_mid_unchanged_spot_or_inv"] += 1

    print(f"placed={len(placed)}, individual canceled={len(canceled)}, cancel_all events={len(cancel_alls)}")
    print("cancel_reasons (individual _cancel):", dict(cancel_reasons))
    print("cancel_all reasons:", dict(Counter(ca.get("why") for ca in cancel_alls)))
    print("order lifetime (ack_t -> cancel send_t, s):", pctls(lifetimes_s))
    print("requote lifetime (ack_t -> cancel send_t, s):", pctls(requote_lifetimes_s))
    print(f"cancels with lifetime < 1.0s: {sum(lt_1s_reasons.values())} / {len(lifetimes_s)} ({sum(lt_1s_reasons.values())/len(lifetimes_s)*100:.1f}%) -> {dict(lt_1s_reasons)}")
    print(f"requote causes (all): {dict(requote_causes)}")
    print(f"requote causes (<1.0s): {dict(requote_lt1s_causes)}")
    print(f"requote book mid move: {dict(requote_driver)}")

    # Consecutive placements on same side
    by_side = defaultdict(list)
    for oid, p in sorted(placed.items(), key=lambda kv: kv[1]["send_t"]):
        by_side[p["side"]].append(p)
    same_px_replaces = diff_px_1c = diff_px_gt1c = 0
    for side, lst in by_side.items():
        for a, b in zip(lst, lst[1:]):
            if a["id"] in canceled and canceled[a["id"]]["why"] == "requote":
                dp_c = round((b["price"] - a["price"]) * 100)
                if dp_c == 0:
                    same_px_replaces += 1
                elif abs(dp_c) == 1:
                    diff_px_1c += 1
                else:
                    diff_px_gt1c += 1
    print(f"requoted -> next place on same side price delta: 0c={same_px_replaces}, +-1c={diff_px_1c}, >=2c={diff_px_gt1c}")

    # Cancel races analysis with joined marks
    races = [f for f in fills if f.get("cancel_race")]
    non_races = [f for f in fills if not f.get("cancel_race")]
    print(f"\nFills: total={len(fills)}, cancel_races={len(races)} ({len(races)/len(fills)*100 if fills else 0:.1f}%)")
    for label, grp in [("cancel_race", races), ("non_race", non_races)]:
        if not grp:
            continue
        m1 = [f["marks_joined"].get("1") for f in grp if f["marks_joined"].get("1") is not None]
        m5 = [f["marks_joined"].get("5") for f in grp if f["marks_joined"].get("5") is not None]
        m30 = [f["marks_joined"].get("30") for f in grp if f["marks_joined"].get("30") is not None]
        mset = [f["marks_joined"].get("settle") for f in grp if f["marks_joined"].get("settle") is not None]
        print(f"  {label:12s} (n={len(grp)}): "
              f"mk1={round(statistics.fmean(m1), 2) if m1 else None}(n={len(m1)}), "
              f"mk5={round(statistics.fmean(m5), 2) if m5 else None}(n={len(m5)}), "
              f"mk30={round(statistics.fmean(m30), 2) if m30 else None}(n={len(m30)}), "
              f"settle={round(statistics.fmean(mset), 2) if mset else None}(n={len(mset)})")

    venue_cancels = {}
    for v in venue:
        if v["method"] == "POST" and v["path"].startswith("/v1/order/") and v["path"].endswith("/cancel"):
            venue_cancels[v["path"].split("/")[3]] = v
    for f in races:
        oid = f["order"]
        vc = venue_cancels.get(oid)
        mk = f["marks_joined"]
        if vc:
            print(f"  race {oid}: side={f['side']} px={f['price']} fill-cancel_send={(f['t']-vc['send_t'])*1000:+.1f}ms "
                  f"fill-cancel_ack={(f['t']-vc['t'])*1000:+.1f}ms mk1={mk.get('1')} mk5={mk.get('5')} settle={mk.get('settle')}")
        else:
            print(f"  race {oid} (cancel_all): side={f['side']} px={f['price']} mk1={mk.get('1')} mk5={mk.get('5')} settle={mk.get('settle')}")

    # Limiter sim for 85164
    if "85164" in run_id:
        print("\n--- CancelLaneLimiter & Avoidable GET /v1/orders/open Counterfactual on 85164 ---")
        priv_fill_t = {}
        for rec in priv:
            try:
                msg = json.loads(rec["raw"])
            except Exception:
                continue
            ex = (msg.get("orderSubscriptionUpdate") or {}).get("execution") or {}
            od = ex.get("order") or {}
            oid = od.get("id")
            cum = float(ex.get("cumQuantity") or od.get("cumQuantity") or 0.0)
            if oid and cum > 0:
                priv_fill_t.setdefault(oid, rec["t"])

        c_pre = {c["id"]: c["send_t"] for c in canceled.values()}
        p_pre = {p["id"]: p["send_t"] for p in placed.values()}
        events_sim = []
        for v in venue:
            t_req = v["send_t"]
            tag = "other"
            if v["method"] == "POST" and v["path"] == "/v1/orders":
                try:
                    oid = json.loads(v["resp"]).get("id")
                    if oid in p_pre:
                        t_req = p_pre[oid]
                        tag = "create"
                except Exception:
                    pass
            elif v["method"] == "POST" and v["path"].endswith("/cancel"):
                oid = v["path"].split("/")[3]
                if oid in c_pre:
                    t_req = c_pre[oid]
                tag = "cancel"
            elif v["method"] == "GET" and v["path"] == "/v1/orders/open":
                tag = "oo"
            events_sim.append((t_req, v["lane"] == "cancel", tag, v))
        events_sim.sort(key=lambda x: x[0])

        def sim_bucket(ev_list, drop_excess_oo=False):
            tokens = 4.0
            cap = 4.0
            rate = 4.0
            res = 0.4 * cap
            updated = ev_list[0][0]
            waits_create = []
            last_oo = -1e9
            kept = 0
            for t_req, is_cancel, tag, v in ev_list:
                if drop_excess_oo and tag == "oo":
                    is_fill_urgent = any(0 <= ft <= t_req and t_req - ft <= 0.5 for ft in priv_fill_t.values())
                    if not is_fill_urgent and (t_req - last_oo < 4.95):
                        continue
                    last_oo = t_req
                kept += 1
                floor = 0.0 if is_cancel else res
                t_now = max(t_req, updated)
                tokens = min(cap, tokens + (t_now - updated) * rate)
                updated = t_now
                wait = 0.0
                if tokens + 1e-9 < floor + 1.0:
                    wait = (floor + 1.0 - tokens) / rate
                    t_now += wait
                    tokens = min(cap, tokens + wait * rate)
                    updated = t_now
                tokens -= 1.0
                if tag == "create":
                    waits_create.append(wait * 1000.0)
            return kept, waits_create

        k1, w1 = sim_bucket(events_sim, drop_excess_oo=False)
        k2, w2 = sim_bucket(events_sim, drop_excess_oo=True)
        print(f"Limiter sim (actual n={k1} reqs): create wait_ms={pctls(w1)}, >10ms={sum(1 for x in w1 if x>10)}")
        print(f"Limiter sim (Rule A+B n={k2} reqs): create wait_ms={pctls(w2)}, >10ms={sum(1 for x in w2 if x>10)}")


if __name__ == "__main__":
    for rid, dt in [
        ("20261208T150030Z-85164", "2026-12-08"),
        ("20261208T052827Z-81211", "2026-12-08"),
        ("20261208T045750Z-77893", "2026-12-08"),
    ]:
        analyze_churn(rid, dt)
