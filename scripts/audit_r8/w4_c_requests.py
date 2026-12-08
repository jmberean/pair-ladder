"""W4-2 (c): request budget. What each venue request is, what triggered it, and which reads a
safe rule could skip. Also a token-bucket replay of the create waits with those reads removed.

Code paths (strategy/live/app.py, working tree on Dec 8 as read; line numbers as of this audit):
  GET /v1/orders/open   : _recon_read (line ~685), called by _reconcile (~605) from _tick (~2157
                          forced when _force_reconcile and >= force_reconcile_min_s since the last
                          reconcile; ~2163 periodic every reconcile_orders_s=5 s, or 1 s while the
                          private socket is down). _force_reconcile is set by on_private_frame
                          (~2492, every private frame that carries one of our orders), _cancel
                          (~1886, every acked cancel), _cancel_all (~1927), reconcile settle (~748).
  GET /v1/portfolio/positions and GET /v1/account/balances: _recon_read (~722, ~727).
  GET /v1/order/{id}    : _gone (~878) and _lookup_open (~925), reached from _recon_read.
Classification below uses the logs, not the code: a read's trigger is inferred from the nearest
preceding event (private frame, cancel ack, placement) and the gap since the previous read.

Rules replayed (approximate counterfactuals; the rest of the run is held fixed):
  R1 nothing rests: skip a read when the previous listing was empty and no order was placed since.
  R2 nothing changed: skip a periodic read when no private frame, cancel ack or placement came
     since the previous read.
Token bucket replay: CancelLaneLimiter (venues/pm_us/client.py): capacity 4, rate 4/s, reserve
40% for cancels. Arrivals: creates and cancels at their pre-limiter send stamps (placed.send_t,
canceled.send_t, exact); reads at their post-limiter wire stamp (a proxy, labelled).

Usage: uv run python scripts/audit_r8/w4_c_requests.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bisect import bisect_left, bisect_right  # noqa: E402

from w4_c_common import (  # noqa: E402
    RUN_77893,
    RUN_LATEST,
    RUN_PRE_FIX,
    fmt,
    load_run,
    pctls,
    priv_order_frames,
)

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]
CAP, RATE, RESERVE = 4.0, 4.0, 0.4 * 4.0


def quoting_seconds(decisions: list[dict], end_t: float) -> float:
    """Seconds with a live quote, from the decision rows (a row holds until the next one)."""
    total = 0.0
    rows = sorted(decisions, key=lambda r: r["t"])
    for i, r in enumerate(rows):
        nxt = rows[i + 1]["t"] if i + 1 < len(rows) else end_t
        if r.get("key") == "quoting":
            total += min(nxt - r["t"], 5.0)
    return total


def venue_kind(v: dict) -> str:
    p, m = v["path"], v["method"]
    if m == "GET" and p == "/v1/orders/open":
        return "read_open"
    if m == "GET" and p == "/v1/portfolio/positions":
        return "read_positions"
    if m == "GET" and p == "/v1/account/balances":
        return "read_balances"
    if m == "GET" and p.startswith("/v1/order/"):
        return "read_order"
    if m == "GET" and p.startswith("/v1/market"):
        return "read_market"
    if m == "POST" and p == "/v1/orders":
        return "create"
    if m == "POST" and p.endswith("/cancel") and p.startswith("/v1/order/"):
        return "cancel"
    if m == "POST" and p == "/v1/orders/open/cancel":
        return "cancel_all"
    return "other"


def simulate(arrivals: list[tuple[float, str, int]], step: float = 0.001) -> dict[str, list[float]]:
    """Discrete replay of the bucket at 1 ms steps. Cancels (floor 0) are served first from their
    own queue; non-cancels are served FIFO once tokens >= reserve + 1 (the real floor). Returns
    the wait (serve time minus arrival, ms) by kind."""
    from collections import deque
    waits: dict[str, list[float]] = defaultdict(list)
    if not arrivals:
        return waits
    arr = sorted(arrivals, key=lambda x: x[0])
    i, n = 0, len(arr)
    tokens = CAP
    qc: deque = deque()   # cancel queue (arrival times)
    qn: deque = deque()   # non-cancel queue (arrival, kind)
    t = arr[0][0]
    while i < n or qc or qn:
        while i < n and arr[i][0] <= t + 1e-12:
            a, kind, _ = arr[i]
            (qc if kind == "cancel" else qn).append((a, kind))
            i += 1
        tokens = min(CAP, tokens + RATE * step)
        while qc and tokens + 1e-9 >= 1.0:
            a, kind = qc.popleft()
            tokens -= 1.0
            waits[kind].append((t - a) * 1000)
        while qn and tokens + 1e-9 >= RESERVE + 1.0:
            a, kind = qn.popleft()
            tokens -= 1.0
            waits[kind].append((t - a) * 1000)
        t += step
    return waits


def analyse(run_id: str) -> None:
    R = load_run(run_id)
    venue = sorted(R["venue"], key=lambda v: v["send_t"])
    events = R["events"]
    kinds = Counter(venue_kind(v) for v in venue)
    total = len(venue)
    dur = R["end_t"] - R["start_t"]
    qs = quoting_seconds(R["decisions"], R["end_t"])
    print(f"\n===== {run_id}: {total} venue requests in {dur:.0f} s run, quoting {qs:.0f} s "
          f"({qs / max(dur, 1e-9) * 100:.0f}% of run) =====")
    for k, n in kinds.most_common():
        print(f"  {k:16s} n={n:4d}  per quoting minute {n / max(qs / 60, 1e-9):.1f}")

    # Reads of the open listing, with what happened since the previous read.
    priv = priv_order_frames(R["priv"])
    priv_t = sorted(t for frames in priv.values() for t, _, _ in frames)
    placed_t = sorted(e["ack_t"] for e in events if e.get("kind") == "placed")
    cancel_t = sorted(e["t"] for e in events if e.get("kind") == "canceled")
    reads = [v for v in venue if venue_kind(v) == "read_open"]
    listing_n = []
    for v in reads:
        try:
            listing_n.append(len(json.loads(v["resp"]).get("orders", [])))
        except (ValueError, TypeError, AttributeError):
            listing_n.append(None)

    # Private frame states by time (for R4: a NEW frame carries no fill and no change).
    frame_state = sorted((t_, st_) for frames in priv.values() for t_, st_, _ in frames)
    frame_t_list = [x[0] for x in frame_state]

    def between(xs, a, b):
        from bisect import bisect_left, bisect_right
        return bisect_right(xs, b) - bisect_left(xs, a)

    cls = Counter()
    xt = Counter()
    r3 = 0
    r3_idx: set[int] = set()
    r4_reads: set[int] = set()
    reads_seen: list = []
    skip_r1 = skip_r2 = 0
    prev_t = None
    prev_listing_n = None
    nothing_rests_count = 0
    for v, n in zip(reads, listing_n, strict=True):
        reads_seen.append(v)
        t = v["send_t"]
        gap = None if prev_t is None else t - prev_t
        # what happened since the previous read
        a = -1e9 if prev_t is None else prev_t
        n_priv = between(priv_t, a, t)
        n_placed = between(placed_t, a, t)
        n_cancel = between(cancel_t, a, t)
        recent_priv = between(priv_t, t - 1.2, t)
        recent_cancel = between(cancel_t, t - 1.2, t)
        if recent_cancel:
            c = "after_cancel_ack"
        elif recent_priv:
            c = "after_private_frame"
            # R4: every frame in the trigger span is a NEW (acknowledgement) frame
            lo_i = bisect_left(frame_t_list, t - 1.2)
            hi_i = bisect_right(frame_t_list, t)
            span_states = [st_ for _, st_ in frame_state[lo_i:hi_i]]
            if span_states and all(st_.endswith("_NEW") for st_ in span_states) and \
                    prev_t is not None and between(cancel_t, prev_t, t) == 0:
                r4_reads.add(len(reads_seen) - 1)

        elif gap is not None and gap >= 4.8:
            c = "periodic_5s"
        else:
            c = "other_or_reread"
        cls[c] += 1
        xt[(c, "empty" if n == 0 else "nonempty")] += 1
        if n == 0:
            nothing_rests_count += 1
        # R3: after a cancel ack, the only private news since the last read is the terminal frames
        # of orders canceled in that span (their drop needs no listing read).
        if c == "after_cancel_ack" and prev_t is not None:
            news = [(t_, st_) for oid, frames in priv.items()
                    for t_, st_, _ in frames if a < t_ <= t]
            terminal = ("CANCEL", "FILLED", "EXPIRED", "REJECTED")
            non_term = [x for x in news if not any(k in x[1] for k in terminal)]
            if not non_term and n_placed == 0:
                r3 += 1
                r3_idx.add(len(reads_seen) - 1)
        # R1: previous listing empty, nothing placed since: this read cannot show a fill
        if prev_listing_n == 0 and n_placed == 0 and prev_t is not None:
            skip_r1 += 1
        # R2: periodic read with no private frame, cancel or placement since the last read
        if c == "periodic_5s" and n_priv == 0 and n_cancel == 0 and n_placed == 0:
            skip_r2 += 1
        prev_t, prev_listing_n = t, n
    n_empty = sum(1 for x in listing_n if x == 0)
    print(f"  GET /v1/orders/open: n={len(reads)}, listing empty {n_empty} "
          f"({n_empty / max(len(reads), 1) * 100:.0f}%), "
          f"non-empty {sum(1 for x in listing_n if x)}")
    print(f"  trigger (inferred from nearest event): {dict(cls)}")
    print(f"  R4 flags {len(r4_reads)} after-private-frame reads whose trigger frames were "
          f"all NEW acks (no fill, no change)")
    print(f"  R1 flags {skip_r1} reads (listing empty, nothing placed since); R2 flags "
          f"{skip_r2} periodic reads with no change (overlaps R1)")
    print(f"  trigger x listing: {dict(xt)}")
    print(f"  R3 flags {r3} after-cancel reads where the only news since the last read is the "
          f"terminal frames of the cancelled orders (overlaps R1)")

    # Balance and positions reads, by gap since the previous one of the same kind.
    for kind in ("read_positions", "read_balances"):
        rs = [v["send_t"] for v in venue if venue_kind(v) == kind]
        gaps = [b - a for a, b in zip(rs, rs[1:], strict=False)]
        print(f"  {kind}: n={len(rs)}, gaps {fmt(pctls(gaps))} s; gaps >= 55 s: "
              f"{sum(1 for g in gaps if g >= 55)} (the 60 s cadence)")

    # Create waits: actual (hot log) vs bucket replay, with and without R1/R2 reads.
    creates = [e for e in events if e.get("kind") == "placed"]
    hot_wait = [R["hot"][e["id"]]["limiter_wait_ms"] for e in creates
                if e["id"] in R["hot"] and R["hot"][e["id"]].get("limiter_wait_ms") is not None]
    print(f"  create limiter wait (hot log): {fmt(pctls(hot_wait), 1)} ms; "
          f">10 ms: {sum(1 for x in hot_wait if x > 10)}")

    # Creates: pre-limiter stamp on the placed event. Cancels: the canceled event's pre-limiter
    # send (cancel lane, floor 0); cancel_all from the venue record (its wire stamp, a proxy).
    cr = [(e["send_t"], "create", 0) for e in creates]
    cancel_only = [(e["send_t"], "cancel", 0) for e in events if e.get("kind") == "canceled"]
    cancel_only += [(v["send_t"], "cancel", 0) for v in venue if venue_kind(v) == "cancel_all"]
    reads_only = [(v["send_t"], "read", 0) for v in venue
                  if venue_kind(v) not in ("create", "cancel", "cancel_all")]
    arrivals = cr + cancel_only + reads_only
    w_base = simulate(arrivals)
    print(f"  bucket replay, as run: create wait {fmt(pctls(w_base['create']), 1)} ms "
          f"(hot log {fmt(pctls(hot_wait), 1)})")

    # Remove R1 reads, then R1+R2.
    drop1, drop2 = set(), set()
    prev_listing_n, prev_t = None, None
    for i, (v, n) in enumerate(zip(reads, listing_n, strict=True)):
        t = v["send_t"]
        if prev_t is not None and prev_listing_n == 0 and between(placed_t, prev_t, t) == 0:
            drop1.add(i)
        c_gap = None if prev_t is None else t - prev_t
        recent = between(priv_t, t - 1.2, t) + between(cancel_t, t - 1.2, t)
        if (i not in drop1 and c_gap is not None and c_gap >= 4.8 and recent == 0
                and between(priv_t, prev_t, t) == 0 and between(cancel_t, prev_t, t) == 0
                and between(placed_t, prev_t, t) == 0):
            drop2.add(i)
        prev_t, prev_listing_n = t, n
    # R4 flags are computed on the full timeline; R3 flags likewise. Union with R1.
    drop_union = drop1 | r3_idx | r4_reads
    reads_union = [(v["send_t"], "read", 0) for i, v in enumerate(reads) if i not in drop_union]
    wu = simulate(cr + cancel_only + reads_union)
    print(f"  R1 u R3 u R4 removes {len(drop_union)} reads; create wait "
          f"{fmt(pctls(wu['create']), 1)} ms, >10 ms {sum(1 for x in wu['create'] if x > 10)}")
    reads_r1 = [(v["send_t"], "read", 0) for i, v in enumerate(reads) if i not in drop1]
    reads_r12 = [(v["send_t"], "read", 0) for i, v in enumerate(reads)
                 if i not in drop1 and i not in drop2]
    w1 = simulate(cr + cancel_only + reads_r1)
    w12 = simulate(cr + cancel_only + reads_r12)
    print(f"  with R1 removed ({len(drop1)} reads): create wait {fmt(pctls(w1['create']), 1)} ms, "
          f">10 ms {sum(1 for x in w1['create'] if x > 10)}")
    print(f"  with R1+R2 removed ({len(drop1) + len(drop2)} reads): create wait "
          f"{fmt(pctls(w12['create']), 1)} ms, >10 ms {sum(1 for x in w12['create'] if x > 10)}")


def main() -> None:
    for rid in RUNS:
        analyse(rid)


if __name__ == "__main__":
    main()
