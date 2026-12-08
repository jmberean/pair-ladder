"""W4-1 (c): per-order latency waterfall for creates and cancels, from the run logs.

Stages (all wall-clock seconds, our clock; the NTP offset is +-2 ms so it is ignored):
  book  : last book frame received (placed.book_t = Book.recv, set in strategy/live/app.py _tick)
  dec   : decision_t (after the tick's reconcile and K/settlement stages, before _act)
  send  : placed.send_t (stamped in app.py _place BEFORE the client's limiter wait)
  wire  : raw venue record send_t (stamped in client.py _once AFTER the limiter, the true wire)
  ack   : placed.ack_t (create returned)
  priv  : our receive time of the first private WS frame that shows the order

Checks printed: venue send_t vs placed send_t (limiter wait), venue ms vs hot sent_to_ack_ms,
and how many creates were sent after another request in the same tick (serialised awaits).
Intervals: window-clustered bootstrap 95% for the median of book->wire (unit = 5 min window).

Usage: uv run python scripts/audit_r8/w4_c_waterfall.py
"""

from __future__ import annotations

import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from w4_c_common import (  # noqa: E402
    RUN_77893,
    RUN_LATEST,
    RUN_PRE_FIX,
    cluster_ci_quantile,
    fmt,
    load_run,
    pctls,
    priv_order_frames,
    window_at,
    windows_of,
)

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]


def venue_index(venue: list[dict]) -> tuple[dict, dict, list[dict]]:
    """Create records by order id, cancel records by order id, and all records."""
    creates, cancels = {}, {}
    for v in venue:
        if v["method"] == "POST" and v["path"] == "/v1/orders" and v.get("status") == 200:
            try:
                oid = json.loads(v["resp"]).get("id")
            except (ValueError, TypeError, AttributeError):
                oid = None
            if oid:
                creates[oid] = v
        elif v["method"] == "POST" and v["path"].startswith("/v1/order/") and \
                v["path"].endswith("/cancel"):
            cancels.setdefault(v["path"].split("/")[3], []).append(v)
    return creates, cancels, venue


def analyse(run_id: str) -> dict:
    R = load_run(run_id)
    events = R["events"]
    wins = windows_of(events)
    creates, cancels, venue = venue_index(R["venue"])
    priv = priv_order_frames(R["priv"])
    placed = [e for e in events if e.get("kind") == "placed"]
    canc = [e for e in events if e.get("kind") == "canceled"]

    # All requests sorted by send time, for the "sent after another request" check.
    reqs = sorted(((v["send_t"], v["send_t"] + v["ms"] / 1000.0, v["method"] + " " + v["path"])
                   for v in venue), key=lambda x: x[0])

    st = defaultdict(list)            # stage name -> values (ms)
    by_win = defaultdict(lambda: defaultdict(list))  # window -> stage -> values
    checks = defaultdict(int)
    serial = defaultdict(list)        # "first" / "after_request" -> dec->send ms
    limiter_vs_hot = []
    wire_vs_hot = []
    for e in placed:
        oid = e["id"]
        h = R["hot"].get(oid, {})
        vc = creates.get(oid)
        bt, dt, st_t, at = e.get("book_t"), e.get("decision_t"), e.get("send_t"), e.get("ack_t")
        w = window_at(wins, st_t or e["t"]) or "?"
        vals = {}
        if bt is not None and dt is not None:
            vals["book_to_dec"] = (dt - bt) * 1000
        if dt is not None and st_t is not None:
            vals["dec_to_send"] = (st_t - dt) * 1000
            # any request whose wire send falls between the decision and our send
            prior = [r for r in reqs if dt <= r[0] < st_t]
            if prior:
                checks["sent_after_another_request_in_tick"] += 1
                serial["after_request"].append((st_t - dt) * 1000)
            else:
                serial["clean"].append((st_t - dt) * 1000)
        if vc is not None:
            wire_t = vc["send_t"]
            vals["send_to_wire"] = (wire_t - st_t) * 1000      # client limiter + semaphore wait
            vals["wire"] = vc["ms"]                              # HTTP round trip (ms)
            if h.get("sent_to_ack_ms") is not None:
                wire_vs_hot.append(vc["ms"] - h["sent_to_ack_ms"])
            if h.get("limiter_wait_ms") is not None:
                limiter_vs_hot.append((wire_t - st_t) * 1000 - h["limiter_wait_ms"])
            if bt is not None:
                vals["book_to_wire"] = (wire_t - bt) * 1000
            if at is not None:
                vals["wire_to_ack_hdr"] = (at - (wire_t + vc["ms"] / 1000.0)) * 1000
                if bt is not None:
                    vals["book_to_ack"] = (at - bt) * 1000
        frames = priv.get(oid, [])
        if frames and at is not None:
            vals["ack_to_priv"] = (frames[0][0] - at) * 1000
            if frames[0][0] < at:
                checks["private_frame_before_http_ack"] += 1
            if bt is not None:
                vals["book_to_priv"] = (frames[0][0] - bt) * 1000
        for k, v in vals.items():
            st[k].append(v)
            by_win[w][k].append(v)
    # Cancels: send -> wire -> ack (the cancel lane has no limiter wait) and -> private terminal.
    cst = defaultdict(list)
    for c in canc:
        oid = c["id"]
        cl = [v for v in cancels.get(oid, []) if abs(v["send_t"] - c["send_t"]) < 0.5]
        if cl:
            cst["send_to_wire"].append((cl[0]["send_t"] - c["send_t"]) * 1000)
            cst["wire"].append(cl[0]["ms"])
        term = [f for f in priv.get(oid, []) if any(k in f[1] for k in ("CANCEL", "FILLED"))]
        if term:
            cst["send_to_priv_term"].append((term[0][0] - c["send_t"]) * 1000)
            if term[0][0] < c["send_t"]:
                checks["cancel_terminal_frame_before_send"] += 1
    return {"run": run_id, "placed": len(placed), "canceled": len(canc), "st": st,
            "by_win": by_win, "checks": checks, "serial": serial, "cst": cst,
            "limiter_vs_hot": limiter_vs_hot, "wire_vs_hot": wire_vs_hot, "R": R}


def report(res: dict) -> None:
    run = res["run"]
    print(f"\n===== {run}: placed={res['placed']} canceled={res['canceled']} =====")
    order = ["book_to_dec", "dec_to_send", "send_to_wire", "wire", "wire_to_ack_hdr",
             "book_to_wire", "book_to_ack", "ack_to_priv", "book_to_priv"]
    for k in order:
        if k in res["st"]:
            print(f"  {k:18s} {fmt(pctls(res['st'][k]))}  ms")
    for k in ("clean", "after_request"):
        if res["serial"].get(k):
            print(f"  dec_to_send [{k:13s}] {fmt(pctls(res['serial'][k]))}  ms")
    for k in ("send_to_wire", "wire", "send_to_priv_term"):
        if res["cst"].get(k):
            print(f"  cancel {k:16s} {fmt(pctls(res['cst'][k]))}  ms")
    lv = res["limiter_vs_hot"]
    wv = res["wire_vs_hot"]
    if lv:
        print(f"  check: venue wire - placed send minus hot limiter_wait_ms: max abs "
              f"{max(abs(x) for x in lv):.2f} ms (n={len(lv)})")
    if wv:
        print(f"  check: venue HTTP ms minus hot sent_to_ack_ms: max abs "
              f"{max(abs(x) for x in wv):.2f} ms (n={len(wv)})")
    print(f"  counts: {dict(res['checks'])}")
    # Mean decomposition: book->wire = book->decision + decision->send + send->wire, exactly,
    # per order, so the three means add up to the mean of book->wire.
    parts = {k: res["st"][k] for k in ("book_to_dec", "dec_to_send", "send_to_wire")}
    if all(parts.values()) and res["st"].get("book_to_wire"):
        m = {k: sum(v) / len(v) for k, v in parts.items()}
        tot = sum(m.values())
        share = ", ".join(f"{k} {m[k]:.1f} ms ({m[k] / tot * 100:.0f}%)" for k in m)
        print(f"  mean book->wire {tot:.1f} ms = {share}")
    lo, hi = cluster_ci_quantile({w: v.get("book_to_wire", []) for w, v in res["by_win"].items()},
                                 0.5)
    if lo is not None:
        print(f"  book_to_wire median, window-clustered 95% CI: [{lo:.1f}, {hi:.1f}] ms "
              f"over {len(res['by_win'])} windows")
    lo, hi = cluster_ci_quantile({w: v.get("book_to_wire", []) for w, v in res["by_win"].items()},
                                 0.95)
    if lo is not None:
        print(f"  book_to_wire p95, window-clustered 95% CI: [{lo:.1f}, {hi:.1f}] ms")


def loop_cadence(R: dict) -> None:
    """Mean loop period from the stop record's loop counter (loop_interval_s is 0.05 s)."""
    dur = max(1e-9, R["end_t"] - R["start_t"])
    n_loops = None
    for e in R["events"]:
        if e.get("kind") == "stop" and isinstance(e.get("stats"), dict):
            n_loops = e["stats"].get("loops")
    if n_loops:
        print(f"  loops {n_loops} in {dur:.0f} s: {dur / n_loops * 1000:.1f} ms per loop "
              f"(sleep 50 ms; the rest is tick work)")


def main() -> None:
    for rid in RUNS:
        res = analyse(rid)
        report(res)
        loop_cadence(res["R"])


if __name__ == "__main__":
    main()
