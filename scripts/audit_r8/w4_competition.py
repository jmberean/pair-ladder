"""W4-4: Competitor requote & pennying speed across Dec 7-8 runs, decomposition of
competition.jsonl 'penny' events (intentional behind-touch vs active pennying),
and honest assessment of internal speedup vs 0.5-1.5s venue lead and ~64ms wire floor.
"""

from __future__ import annotations

import json
import math
import statistics
from bisect import bisect_left, bisect_right
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"


def pctls(xs: list[float]) -> dict:
    v = sorted(x for x in xs if x is not None and not math.isnan(x))
    n = len(v)
    if not n:
        return {"n": 0}
    out = {"n": n, "min": round(v[0], 2), "max": round(v[-1], 2), "mean": round(statistics.fmean(v), 2)}
    for q in (0.10, 0.50, 0.95):
        k = (n - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        out[f"p{int(q*100)}"] = round(v[lo] + (v[hi] - v[lo]) * (k - lo), 2)
    return out


def analyze_all_competition() -> None:
    print("==================== COMPETITOR SPEED ACROSS DEC 7-8 RUNS ====================")
    # 1. From competition_*.jsonl and kpi_*.jsonl (rolling/final summary per run)
    comp_by_run = defaultdict(list)
    for date in ("2026-12-07", "2026-12-08"):
        p = LIVE_DIR / f"competition_{date}.jsonl"
        if not p.exists():
            continue
        for line in p.open():
            r = json.loads(line)
            comp_by_run[(date, r["run"])].append(r)

    # Also read latest summary_*.json for each run to get competition summary (requote_ms_p50/p95, etc.)
    summaries = {}
    for sf in sorted(LIVE_DIR.glob("summary_*.json")):
        d = json.loads(sf.read_text())
        rid = sf.stem.replace("summary_", "")
        summaries[rid] = d

    all_pen_ms = []
    for (date, rid), rows in sorted(comp_by_run.items()):
        ms_vals = [r["ms_after_place"] for r in rows if r.get("ms_after_place") is not None]
        all_pen_ms.extend(ms_vals)
        s = summaries.get(rid, {})
        comp_sum = (s.get("kpis") or {}).get("competition") or {}
        print(f"{rid:24s}: penny_n={len(ms_vals):3d} pen_ms={pctls(ms_vals)} | "
              f"pennied_share={comp_sum.get('pennied_share')} alone={comp_sum.get('alone_share')} "
              f"requote_ms(n={comp_sum.get('requotes_seen')} p50={comp_sum.get('requote_ms_p50')} p95={comp_sum.get('requote_ms_p95')})")

    print(f"\nPOOLED competition.jsonl penny ms_after_place across all Dec 7-8 runs: {pctls(all_pen_ms)}")

    # 2. Decompose 85164, 81211, 77893 penny events:
    # Check whether the order was ALREADY behind the touch at placement (or at ack_t) vs pennied AFTER resting at touch!
    print("\n==================== PENNY DECOMPOSITION (85164, 81211, 77893) ====================")
    for date, rid in [
        ("2026-12-08", "20261208T150030Z-85164"),
        ("2026-12-08", "20261208T052827Z-81211"),
        ("2026-12-08", "20261208T045750Z-77893"),
    ]:
        evs = [json.loads(l) for l in (LIVE_DIR / f"events_{date}.jsonl").open() if rid in l]
        decs = [json.loads(l) for l in (LIVE_DIR / f"decisions_{date}.jsonl").open() if rid in l]
        comps = comp_by_run[(date, rid)]
        placed = {e["id"]: e for e in evs if e.get("kind") == "placed"}
        dec_ts = [d["t"] for d in decs]

        already_behind_at_place = []
        already_pennied_at_first_tick = []
        truly_pennied_later = []
        unmatched = 0

        for c in comps:
            oid = c["order"]
            p = placed.get(oid)
            if not p:
                unmatched += 1
                continue
            ack_ms = p.get("ms", 0.0)
            ms_after = c["ms_after_place"]
            # Find decision at placement
            idx = bisect_left(dec_ts, p["decision_t"] or p["send_t"])
            dp = decs[idx] if idx < len(decs) else None
            # Was our placed price strictly behind the venue best bid/ask at placement decision?
            behind_at_dec = False
            if dp and dp.get("venue"):
                v = dp["venue"]
                if p["side"] == "bid" and v.get("bid") is not None and p["price"] < v["bid"] - 1e-9:
                    behind_at_dec = True
                elif p["side"] == "ask" and v.get("ask") is not None and p["price"] > v["ask"] + 1e-9:
                    behind_at_dec = True

            # Note: _after_tick runs right after _act(), so first observation is at ack_t + ~1-5ms
            # (or on next tick +50ms if 1st order waited for 2nd order!).
            # Specifically, c["t"] <= p["ack_t"] + 0.060 means it was ALREADY pennied on the VERY FIRST _after_tick after ack!
            first_tick_after_ack = (c["t"] - p["ack_t"]) * 1000.0 <= 60.0
            if behind_at_dec:
                already_behind_at_place.append(ms_after)
            elif first_tick_after_ack:
                already_pennied_at_first_tick.append(ms_after)
            else:
                truly_pennied_later.append(ms_after)

        print(f"Run {rid} (placed={len(placed)}, penny_events={len(comps)}):")
        print(f"  1) Intentionally behind touch at placement dec : n={len(already_behind_at_place):3d} ({len(already_behind_at_place)/len(comps)*100:.1f}%) ms={pctls(already_behind_at_place)}")
        print(f"  2) At touch at dec, already pennied by 1st tick : n={len(already_pennied_at_first_tick):3d} ({len(already_pennied_at_first_tick)/len(comps)*100:.1f}%) ms={pctls(already_pennied_at_first_tick)}")
        print(f"  3) Rested at touch >=1 tick, pennied later     : n={len(truly_pennied_later):3d} ({len(truly_pennied_later)/len(comps)*100:.1f}%) ms={pctls(truly_pennied_later)}")

    # 3. Honest analysis of speedup value vs 0.5-1.5s venue lead & ~64ms wire floor
    print("\n==================== SPEEDUP VS VENUE LEAD & WIRE FLOOR (85164, 81211, 77893) ====================")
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
        evs = [json.loads(l) for l in (LIVE_DIR / f"events_{date}.jsonl").open() if rid in l]
        placed = {e["id"]: e for e in evs if e.get("kind") == "placed"}
        canceled = {e["id"]: e for e in evs if e.get("kind") == "canceled"}

        # For each fill: measure our_time_s (time from quote to fill) and spot_move_1s_bp / flow_1s
        # Check how many fills happened within <100ms, <200ms, <500ms of quote placement or cancel
        fill_ages_ms = []
        race_ages = []
        fill_spot_1s = []
        mk5_all = []
        mk5_fast = []
        for fid, f in fills.items():
            m = marks.get(fid, {})
            mk5 = m.get("5")
            if mk5 is not None:
                mk5_all.append(mk5)
            age_ms = (f["t"] - f["t_quote"]) * 1000.0
            fill_ages_ms.append(age_ms)
            if age_ms < 200.0 and mk5 is not None:
                mk5_fast.append(mk5)
            if f.get("spot_move_1s_bp") is not None:
                fill_spot_1s.append(abs(f["spot_move_1s_bp"]))

        # Check cancel_races: in 85164, how many of the 4 cancel_races had fill - cancel_send < 27 ms (our median book_to_decision)?
        vc_map = {}
        for v in (json.loads(l) for l in (LIVE_DIR / "raw" / f"venue_{date}.jsonl").open() if rid in l):
            if v["method"] == "POST" and v["path"].endswith("/cancel"):
                vc_map[v["path"].split("/")[3]] = v
        savable_by_27ms = 0
        races_n = 0
        for fid, f in fills.items():
            if f.get("cancel_race"):
                races_n += 1
                vc = vc_map.get(f["order"])
                if vc and (f["t"] - vc["send_t"]) * 1000.0 > -27.0 and (f["t"] - vc["send_t"]) * 1000.0 < 30.0:
                    # Wait: if cancel had left 27ms earlier, fill - (cancel_send - 27ms) > 0? No:
                    # cancel reaches venue at cancel_send + 21ms (one-way). Fill happened at f["t"].
                    # If we cut book_to_decision by 27ms, cancel reaches venue 27ms earlier ->
                    # races with fill_t - cancel_send_t in [0, 27ms]? Wait: fill_t is private WS arrival!
                    # Private WS arrival is ~6ms after exchange match, and cancel_send is when cancel leaves!
                    # So if cancel left 27ms earlier, it would beat fills where f["t"] - cancel_send_t > ~0 ms (if <27ms earlier)!
                    savable_by_27ms += 1
        print(f"Run {rid}: fills={len(fills)}, fill age from t_quote (ms): {pctls(fill_ages_ms)}, "
              f"|spot_move_1s_bp| at fill: {pctls(fill_spot_1s)}, races={races_n}, races with fill-cancel_send in (-27, +30)ms={savable_by_27ms}")


if __name__ == "__main__":
    analyze_all_competition()
