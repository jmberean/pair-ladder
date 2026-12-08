"""W4-3 (c): cancel and replace churn that buys nothing, per run and per minute of quoting.

Counts (all from the run logs; "placed" = create acked, "canceled" = our cancel acked):
  dup     : a second cancel sent for an order id we already cancelled (the venue answers 200 both
            times). Gap = first cancel ack -> second cancel send. Cause: strategy/live/app.py
            _act resets cancel_acked after cancel_retry_s (1 s) while the order is still tracked.
  rapid   : a create on a side within 1 s of the previous create on that side (send to send).
  req1s   : a requote cancel of an order alive for under 1 s (ack -> cancel send).
  refresh : good-till refresh cancels (dead-man replace, plan 7.7).
  wasted  : a cancel sent after the venue had already shown that order FILLED (no effect).
  race    : a fill that the venue showed between our cancel send and its ack (the cancel lost).
  cooldown: seconds a side was wanted but not resting while min_requote_ms held the re-place
            (from the decision rows' wants/own and the last create per side; step function).

Intervals: none of these is a per-window effect size here; they are counts and rates. Where a
share is quoted, the window-clustered 95% interval is printed (unit = 5 min window).

Usage: uv run python scripts/audit_r8/w4_c_churn.py
"""

from __future__ import annotations

import bisect
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from w4_c_common import (  # noqa: E402
    RUN_77893,
    RUN_LATEST,
    RUN_PRE_FIX,
    fmt,
    load_run,
    pctls,
    priv_order_frames,
    window_at,
    windows_of,
)
from w4_c_competition import mid_at, touch_series  # noqa: E402

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]
MIN_REQUOTE_S = 1.5   # config/live_us.toml min_requote_ms = 1500


def quoting_minutes(R: dict) -> float:
    rows = sorted(R["decisions"], key=lambda r: r["t"])
    tot = 0.0
    for i, r in enumerate(rows):
        nxt = rows[i + 1]["t"] if i + 1 < len(rows) else R["end_t"]
        if r.get("key") == "quoting":
            tot += min(nxt - r["t"], 5.0)
    return tot / 60.0


def cooldown_seconds(R: dict, creates: list[dict]) -> tuple[float, float]:
    """(seconds wanted-but-not-resting, of which inside the min_requote cooldown)."""
    rows = sorted([r for r in R["decisions"] if r.get("kind") == "decision"], key=lambda r: r["t"])
    by_side: dict[str, list[float]] = defaultdict(list)
    for c in creates:
        if not c.get("exit"):
            by_side[c["side"]].append(c["send_t"])
    for v in by_side.values():
        v.sort()

    def last_place(side: str, t: float) -> float | None:
        xs = by_side.get(side, [])
        i = bisect.bisect_right(xs, t) - 1
        return xs[i] if i >= 0 else None

    absent = blocked = 0.0
    for i, r in enumerate(rows):
        nxt = rows[i + 1]["t"] if i + 1 < len(rows) else R["end_t"]
        dur = min(nxt - r["t"], 5.0)
        if dur <= 0 or (r.get("key") != "quoting" and not r.get("own")):
            continue
        own_sides = {o[0] for o in (r.get("own") or [])}
        for w in r.get("wants") or []:
            side = w[0]
            if side in own_sides:
                continue
            absent += dur
            lp = last_place(side, r["t"])
            if lp is not None:
                expiry = lp + MIN_REQUOTE_S
                blocked += max(0.0, min(r["t"] + dur, expiry) - r["t"])
    return absent, blocked


def analyse(run_id: str) -> None:
    R = load_run(run_id)
    wins = windows_of(R["events"])
    events = R["events"]
    creates = [e for e in events if e.get("kind") == "placed"]
    cancels = [e for e in events if e.get("kind") == "canceled"]
    priv = priv_order_frames(R["priv"])
    qmin = quoting_minutes(R)
    print(f"\n===== {run_id}: creates {len(creates)}, our cancels {len(cancels)}, "
          f"quoting {qmin:.1f} min =====")
    if not creates:
        return

    # Duplicate cancels, and the gap between the first ack and the second send.
    by_id: dict[str, list[dict]] = defaultdict(list)
    for c in cancels:
        by_id[c["id"]].append(c)
    dups = [v for v in by_id.values() if len(v) > 1]
    extra = sum(len(v) - 1 for v in dups)
    gaps = []
    for v in dups:
        v = sorted(v, key=lambda x: x["send_t"])
        gaps.append((v[1]["send_t"] - v[0]["t"]) * 1000)
    print(f"  dup    : {extra} extra cancel sends on {len(dups)} orders "
          f"({extra / max(len(cancels), 1) * 100:.0f}% of our cancels); "
          f"ack->second send {fmt(pctls(gaps), 0)} ms")

    # Rapid re-creates on a side.
    rapid = 0
    per_side = defaultdict(list)
    for c in sorted(creates, key=lambda x: x["send_t"]):
        if c.get("exit"):
            continue
        per_side[c["side"]].append(c["send_t"])
    for xs in per_side.values():
        rapid += sum(1 for a, b in zip(xs, xs[1:], strict=False) if b - a < 1.0)
    print(f"  rapid  : {rapid} creates within 1 s of the previous create on the same side "
          f"({rapid / max(len(creates), 1) * 100:.0f}% of creates)")

    # Requote cancels of orders alive under 1 s; refresh cancels; wasted cancels; races.
    req = [c for c in cancels if c.get("why") == "requote"]
    ack_by_id = {c["id"]: c for c in creates}
    life = []
    for c in req:
        p = ack_by_id.get(c["id"])
        if p is not None:
            life.append(c["send_t"] - p["ack_t"])
    short = sum(1 for x in life if x < 1.0)
    refresh = sum(1 for c in cancels if c.get("why") == "refresh good-till")
    print(f"  req1s  : requote cancels {len(req)}, of which the order lived < 1 s: {short} "
          f"({short / max(len(req), 1) * 100:.0f}%); lifetime {fmt(pctls(life), 2)} s")
    print(f"  refresh: good-till refresh cancels {refresh}")

    wasted = 0
    race = 0
    for c in cancels:
        frames = priv.get(c["id"], [])
        filled_before = [t for t, st, cum in frames if "FILLED" in st and t < c["send_t"]]
        if filled_before:
            wasted += 1
        filled_during = [t for t, st, cum in frames
                         if ("FILLED" in st or (cum or 0) > 0) and c["send_t"] <= t <= c["t"] + 0.5]
        if filled_during and not filled_before:
            race += 1
    print(f"  wasted : {wasted} cancels sent after the venue had shown the order FILLED")
    print(f"  race   : {race} cancels where the venue showed a fill between our send and ack")

    absent, blocked = cooldown_seconds(R, creates)
    print(f"  cooldown: wanted-but-not-resting {absent:.0f} s "
          f"({absent / max(qmin * 60, 1e-9) * 100:.0f}% of quoting time); inside the "
          f"{MIN_REQUOTE_S:.1f} s re-place cooldown {blocked:.0f} s "
          f"({blocked / max(qmin * 60, 1e-9) * 100:.0f}% of quoting time)")

    # Requotes that bought nothing: the venue mid moved >= 1c from the placement mid by the time
    # we cancelled, then came back within 0.5c of it inside 5 s (the old quote was fine).
    req_rows = []
    if req:
        ts_all = touch_series(R["date"], min(c["send_t"] for c in req) - 1,
                              max(c["send_t"] for c in req) + 6)
        for c in req:
            p = ack_by_id.get(c["id"])
            if p is None:
                continue
            slug = window_at(wins, c["send_t"]) or ""
            if slug not in ts_all:
                continue
            ts, bb, ba = ts_all[slug]
            m_p = mid_at(ts, bb, ba, p.get("book_t") or p["send_t"])
            m_c = mid_at(ts, bb, ba, c["send_t"])
            m_5 = mid_at(ts, bb, ba, c["send_t"] + 5.0)
            if None in (m_p, m_c, m_5):
                continue
            moved = abs(m_c - m_p) >= 0.0099
            reverted = moved and abs(m_5 - m_p) <= 0.0051
            req_rows.append((slug, moved, reverted))
        if req_rows:
            n_r = len(req_rows)
            n_m = sum(1 for x in req_rows if x[1])
            n_rv = sum(1 for x in req_rows if x[2])
            print(f"  requote mid check (raw_ws): {n_r} requotes with a mid; mid moved >=1c by the "
                  f"cancel {n_m} ({n_m / n_r * 100:.0f}%); moved and came back within 0.5c "
                  f"inside 5 s {n_rv} ({n_rv / n_r * 100:.0f}%)")
            wins_r = len({x[0] for x in req_rows})
            print(f"    (n={n_r} requotes, {wins_r} windows)")

    # Duplicates by window (unit = window): how many windows had any, and the spread.
    wmap = windows_of(events)
    dup_by_win: Counter = Counter()
    all_by_win: Counter = Counter()
    for v in by_id.values():
        v = sorted(v, key=lambda x: x["send_t"])
        for k, c in enumerate(v):
            w = window_at(wmap, c["send_t"]) or "?"
            all_by_win[w] += 1
            if k > 0:
                dup_by_win[w] += 1
    print(f"  duplicates by window: {sum(1 for w in all_by_win if dup_by_win[w] > 0)} of "
          f"{len(all_by_win)} windows had one; per window "
          f"{ {w: dup_by_win[w] for w in all_by_win} }")


def main() -> None:
    for rid in RUNS:
        analyse(rid)


if __name__ == "__main__":
    main()
