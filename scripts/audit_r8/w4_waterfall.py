"""W4-1: Per-order latency waterfall (creates and cancels) for 85164 vs 81211 / 77893.

Joins hot_*.jsonl, events_*.jsonl, raw/venue_*.jsonl, raw/private_*.jsonl,
and data/us/raw_ws/date=2026-12-08/15.jsonl.gz.
"""

from __future__ import annotations

import gzip
import json
import math
import statistics
from bisect import bisect_left
from collections import defaultdict
from pathlib import Path

from venues.pm_us.ws import _ts_ns

ROOT = Path(__file__).resolve().parents[2]
LIVE_DIR = ROOT / "data" / "live_us" / "live"
RAW_WS_15 = ROOT / "data" / "us" / "raw_ws" / "date=2026-12-08" / "15.jsonl.gz"

RUNS = [
    ("20261208T150030Z-85164", "2026-12-08"),
    ("20261208T052827Z-81211", "2026-12-08"),
    ("20261208T045750Z-77893", "2026-12-08"),
]


def pctls(xs: list[float], qs=(0.10, 0.50, 0.95, 0.99)) -> dict[str, float | int | None]:
    v = sorted(x for x in xs if x is not None and not math.isnan(x))
    n = len(v)
    if not n:
        return {"n": 0, **{f"p{int(q*100)}": None for q in qs}, "min": None, "max": None}
    out: dict[str, float | int | None] = {"n": n, "min": round(v[0], 3), "max": round(v[-1], 3)}
    for q in qs:
        k = (n - 1) * q
        lo, hi = math.floor(k), math.ceil(k)
        out[f"p{int(q*100)}"] = round(v[lo] + (v[hi] - v[lo]) * (k - lo), 3)
    out["mean"] = round(statistics.fmean(v), 3)
    return out


def load_run_streams(run_id: str, date: str) -> dict:
    hot_orders, hot_lags = {}, []
    for line in (LIVE_DIR / f"hot_{date}.jsonl").open():
        if run_id not in line:
            continue
        r = json.loads(line)
        if r.get("run") != run_id:
            continue
        if r.get("kind") == "order":
            hot_orders[r["id"]] = r
        elif r.get("kind") == "lag":
            hot_lags.append(r)

    events = []
    for line in (LIVE_DIR / f"events_{date}.jsonl").open():
        if run_id not in line:
            continue
        r = json.loads(line)
        if r.get("run") == run_id:
            events.append(r)

    venue = []
    for line in (LIVE_DIR / "raw" / f"venue_{date}.jsonl").open():
        if run_id not in line:
            continue
        r = json.loads(line)
        if r.get("run") == run_id:
            venue.append(r)

    priv = []
    for line in (LIVE_DIR / "raw" / f"private_{date}.jsonl").open():
        if run_id not in line:
            continue
        r = json.loads(line)
        if r.get("run") == run_id:
            priv.append(r)

    return {"hot_orders": hot_orders, "hot_lags": hot_lags, "events": events, "venue": venue, "priv": priv}


def extract_priv_order_frames(priv: list[dict]) -> dict[str, list[tuple[float, str, float | None, str | None]]]:
    """Map order_id -> [(recv_t, state, cum_qty, raw_transact_or_update_time), ...]"""
    out: dict[str, list[tuple[float, str, float | None, str | None]]] = defaultdict(list)

    def walk(obj, t: float) -> None:
        if isinstance(obj, dict):
            oid = obj.get("id")
            if isinstance(oid, str) and "state" in obj and "marketSlug" in obj:
                state = str(obj.get("state") or "")
                cum = obj.get("cumQuantity")
                cum_f = float(cum) if cum is not None else None
                ut = obj.get("updateTime") or obj.get("createTime")
                out[oid].append((t, state, cum_f, ut))
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    walk(v, t)
        elif isinstance(obj, list):
            for it in obj:
                if isinstance(it, (dict, list)):
                    walk(it, t)

    for rec in priv:
        raw_s = rec.get("raw")
        if not raw_s:
            continue
        try:
            msg = json.loads(raw_s)
        except ValueError:
            continue
        walk(msg, rec["t"])
    for k in out:
        out[k].sort(key=lambda x: x[0])
    return out


def load_ws_btc5m(t_min: float, t_max: float) -> dict[str, tuple[list[int], list[float]]]:
    """Return slug -> (sorted recv_ms list, transact_s list) from raw_ws 15.jsonl.gz."""
    by_slug: dict[str, list[tuple[int, float]]] = defaultdict(list)
    lo_ms = int((t_min - 5) * 1000)
    hi_ms = int((t_max + 5) * 1000)
    with gzip.open(RAW_WS_15, "rt") as f:
        for line in f:
            r = json.loads(line)
            rms = r.get("recv_ms")
            if rms is None or rms < lo_ms or rms > hi_ms:
                continue
            msg = r.get("msg") or {}
            md = msg.get("marketData")
            if not isinstance(md, dict):
                continue
            slug = md.get("marketSlug", "")
            if not slug.startswith("cpc-btc-updown-5m-"):
                continue
            ts_ns = _ts_ns(md.get("transactTime"))
            if ts_ns is not None:
                by_slug[slug].append((rms, ts_ns / 1e9))
    res = {}
    for slug, pairs in by_slug.items():
        pairs.sort(key=lambda x: x[0])
        res[slug] = ([p[0] for p in pairs], [p[1] for p in pairs])
    return res


def analyze_run(run_id: str, date: str, use_ws: bool = False) -> None:
    print(f"\n==================== RUN {run_id} ====================")
    s = load_run_streams(run_id, date)
    evs = s["events"]
    venue = s["venue"]
    hot = s["hot_orders"]
    priv_map = extract_priv_order_frames(s["priv"])

    clocks = [e for e in evs if e.get("kind") == "clock"]
    if clocks:
        offs = [c.get("offset_ms") for c in clocks if c.get("offset_ms") is not None]
        print(f"NTP clock offset_ms: n={len(offs)}, min={min(offs):.2f}, max={max(offs):.2f}")

    placed = [e for e in evs if e.get("kind") == "placed"]
    canceled = [e for e in evs if e.get("kind") == "canceled"]
    cancel_errs = [e for e in evs if e.get("kind") == "cancel_error"]
    print(f"placed={len(placed)} (hot={len(hot)}), canceled={len(canceled)}, cancel_error={len(cancel_errs)}")

    # Link placed events to active window slug via window events
    wins = sorted([e for e in evs if e.get("kind") == "window"], key=lambda x: x["t"])

    def window_at_t(t: float) -> str | None:
        for w in reversed(wins):
            if w["start"] <= t < w["end"]:
                return w["slug"]
        return wins[-1]["slug"] if wins else None

    # Link raw/venue POST /v1/orders to placed events by send_t proximity or resp id
    venue_creates = {}
    venue_cancels = {}
    for v in venue:
        if v["method"] == "POST" and v["path"] == "/v1/orders" and v.get("status") == 200:
            try:
                oid = json.loads(v["resp"]).get("id")
            except Exception:
                oid = None
            if oid:
                venue_creates[oid] = v
        elif v["method"] == "POST" and v["path"].startswith("/v1/order/") and v["path"].endswith("/cancel"):
            oid = v["path"].split("/")[3]
            venue_cancels[oid] = v

    ws_data = {}
    if use_ws and placed:
        t0 = min(e["t"] for e in placed)
        t1 = max(e["t"] for e in placed)
        ws_data = load_ws_btc5m(t0, t1)

    # Create waterfall segments
    transact_to_ws_recv = []
    transact_to_book_t = []
    book_to_dec = []
    dec_to_send = []
    dec_to_send_first = []
    dec_to_send_second = []
    lim_wait = []
    wire_ack = []
    book_to_wire = []
    book_to_ack = []
    ack_to_priv_any = []
    ack_to_priv_new = []
    send_to_priv_any = []
    priv_before_ack = 0

    # Group placed by decision_t to distinguish 1st vs 2nd order in same _act()
    by_dec: dict[float, list[dict]] = defaultdict(list)
    for e in placed:
        if e.get("decision_t") is not None:
            by_dec[e["decision_t"]].append(e)
    # Also check cancels that occurred between decision_t and placed.send_t!
    cancel_sends = sorted((v["send_t"], v["send_t"] + v["ms"] / 1000.0, v["path"].split("/")[3])
                          for v in venue_cancels.values())

    dec_to_send_after_cancel = []
    dec_to_send_after_place = []
    dec_to_send_clean = []

    # Pre-index venue non-write GET calls to check what ran before decision_t
    all_gets = [(v["send_t"], v["send_t"] + v["ms"] / 1000.0, v["path"])
                for v in venue if v["method"] == "GET"]

    b2d_with_get_in_between = []
    b2d_no_get_in_between = []

    for e in placed:
        oid = e["id"]
        h = hot.get(oid, {})
        bt = e.get("book_t")
        dt = e.get("decision_t")
        st = e.get("send_t")
        at = e.get("ack_t")
        vc = venue_creates.get(oid)
        wire_send_t = vc["send_t"] if vc else None
        # Note: in _place(), send_t is stamped BEFORE acquire(); venue.send_t is stamped AFTER acquire()!
        wait_ms = h.get("limiter_wait_ms", e.get("wait_ms"))
        sent_to_ack_ms = h.get("sent_to_ack_ms", e.get("ms"))

        if bt is not None and dt is not None:
            b2d = (dt - bt) * 1000.0
            book_to_dec.append(b2d)
            # Did any GET happen in [bt, dt] or overlap [dt - 0.1, dt]?
            had_get = any(not (g_end < bt or g_start > dt) for g_start, g_end, _ in all_gets)
            if had_get:
                b2d_with_get_in_between.append(b2d)
            else:
                b2d_no_get_in_between.append(b2d)

        if dt is not None and st is not None:
            d2s = (st - dt) * 1000.0
            dec_to_send.append(d2s)
            siblings = sorted(by_dec[dt], key=lambda x: x["send_t"])
            idx = [x["id"] for x in siblings].index(oid)
            if idx == 0:
                dec_to_send_first.append(d2s)
            else:
                dec_to_send_second.append(d2s)
            prior_cancel = any(dt <= cs_s <= st for cs_s, _, _ in cancel_sends)
            if prior_cancel:
                dec_to_send_after_cancel.append(d2s)
            elif idx > 0:
                dec_to_send_after_place.append(d2s)
            else:
                dec_to_send_clean.append(d2s)

        if wait_ms is not None:
            lim_wait.append(wait_ms)
        if sent_to_ack_ms is not None:
            wire_ack.append(sent_to_ack_ms)
        if bt is not None and wire_send_t is not None:
            book_to_wire.append((wire_send_t - bt) * 1000.0)
        if bt is not None and at is not None:
            book_to_ack.append((at - bt) * 1000.0)

        pframes = priv_map.get(oid, [])
        if pframes and at is not None and st is not None:
            t_first, st_first, _, _ = pframes[0]
            ack_to_priv_any.append((t_first - at) * 1000.0)
            send_to_priv_any.append((t_first - st) * 1000.0)
            if t_first < at:
                priv_before_ack += 1
            for pt, pstate, _, _ in pframes:
                if "NEW" in pstate or "OPEN" in pstate:
                    ack_to_priv_new.append((pt - at) * 1000.0)
                    break

        if use_ws and bt is not None:
            slug = window_at_t(st or e["t"])
            if slug in ws_data:
                rms_list, ts_list = ws_data[slug]
                bt_ms = int(round(bt * 1000))
                pos = bisect_left(rms_list, bt_ms)
                best_i = None
                best_diff = 1e9
                for cand in (pos - 1, pos, pos + 1):
                    if 0 <= cand < len(rms_list):
                        diff = abs(rms_list[cand] - bt_ms)
                        if diff < best_diff:
                            best_diff = diff
                            best_i = cand
                if best_i is not None and best_diff <= 25:
                    transact_to_ws_recv.append(rms_list[best_i] - ts_list[best_i] * 1000.0)
                    transact_to_book_t.append((bt - ts_list[best_i]) * 1000.0)

    if use_ws and ws_data:
        all_ws_lags = []
        for slug, (rms_list, ts_list) in ws_data.items():
            for rms, ts in zip(rms_list, ts_list):
                all_ws_lags.append(rms - ts * 1000.0)
        print("raw_ws BTC-5m transactTime -> recorder recv_ms (all frames in run window):", pctls(all_ws_lags))
        print("matched raw_ws transactTime -> recorder recv_ms:", pctls(transact_to_ws_recv))
        print("matched raw_ws transactTime -> live book_t:", pctls(transact_to_book_t))

    if s["hot_lags"]:
        ws_p50s = [x["ws_lag_ms_p50"] for x in s["hot_lags"] if x.get("ws_lag_ms_p50") is not None]
        ws_p99s = [x["ws_lag_ms_p99"] for x in s["hot_lags"] if x.get("ws_lag_ms_p99") is not None]
        loop_p50s = [x["loop_lag_ms_p50"] for x in s["hot_lags"] if x.get("loop_lag_ms_p50") is not None]
        loop_p99s = [x["loop_lag_ms_p99"] for x in s["hot_lags"] if x.get("loop_lag_ms_p99") is not None]
        print(f"hot lag_probe (n_min={len(s['hot_lags'])}): ws_lag_p50={ws_p50s}, ws_lag_p99={ws_p99s}")
        print(f"  loop_lag_p50={loop_p50s}, loop_lag_p99={loop_p99s}")

    print("CREATE WATERFALL (ms):")
    print("  book_to_decision_ms       :", pctls(book_to_dec))
    print("    with GET overlap [bt,dt]:", pctls(b2d_with_get_in_between))
    print("    no GET overlap [bt,dt]  :", pctls(b2d_no_get_in_between))
    print("  decision_to_send_ms (all) :", pctls(dec_to_send))
    print("    clean (1st, no cancel)  :", pctls(dec_to_send_clean))
    print("    after prior cancel      :", pctls(dec_to_send_after_cancel))
    print("    2nd order same tick     :", pctls(dec_to_send_after_place))
    print("  limiter_wait_ms           :", pctls(lim_wait))
    print("  sent_to_ack_ms (wire)     :", pctls(wire_ack))
    print("  book_t -> wire_send_t     :", pctls(book_to_wire))
    print("  book_t -> ack_t           :", pctls(book_to_ack))
    print("  send_t -> priv_1st_frame  :", pctls(send_to_priv_any))
    print(f"  ack_t  -> priv_1st_frame  : {pctls(ack_to_priv_any)} (priv_before_ack={priv_before_ack})")

    # Cancel waterfall
    c_wait = []
    c_wire = []
    c_ack_to_priv = []
    c_send_to_priv = []
    c_priv_before_ack = 0
    for c in canceled:
        oid = c["id"]
        c_wait.append(c["wait_ms"])
        c_wire.append(c["cancel_ms"])
        vc = venue_cancels.get(oid)
        c_ack_t = c["t"]
        c_send_t = c["send_t"]
        for pt, pstate, _, _ in priv_map.get(oid, []):
            if "CANCELED" in pstate or "CANCELLED" in pstate or "FILLED" in pstate:
                c_ack_to_priv.append((pt - c_ack_t) * 1000.0)
                c_send_to_priv.append((pt - c_send_t) * 1000.0)
                if pt < c_ack_t:
                    c_priv_before_ack += 1
                break
    print("CANCEL WATERFALL (ms):")
    print("  cancel limiter_wait_ms    :", pctls(c_wait))
    print("  cancel wire_ms            :", pctls(c_wire))
    print("  cancel send_t -> priv_term:", pctls(c_send_to_priv))
    print(f"  cancel ack_t  -> priv_term: {pctls(c_ack_to_priv)} (priv_before_ack={c_priv_before_ack})")


if __name__ == "__main__":
    for idx, (rid, dt) in enumerate(RUNS):
        analyze_run(rid, dt, use_ws=(idx == 0))
