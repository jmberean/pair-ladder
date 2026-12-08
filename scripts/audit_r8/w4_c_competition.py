"""W4-4 (c): how fast the rest of the book reacts to our quotes, at 1 ms resolution, from the raw
market WebSocket recording (data/us/raw_ws/date=*/HH.jsonl.gz, recv_ms = recorder receipt time),
set against our own timing in the run logs.

For each create of a run (BTC 5m only):
  book : our book frame the decision used (placed.book_t)
  send : our create send (placed.send_t, before the limiter)
  ack  : our create ack (placed.ack_t)
  pen  : first raw_ws frame at or after `book` where the touch on our side is better than our
         price (bid above our bid, or ask below our ask). Our own size sits at our price, so it
         is not a penny.
Reports: share pennied at all, share pennied before our ack (the penny was already on the book
when we landed), penny time minus our send and minus our ack, and a what-if: orders that a
faster path (book->ack cut by 20, 40, 60 ms) would have landed before the penny. Shares carry a
window-clustered bootstrap 95% interval. The app's own tick-level penny log is printed for
comparison; its numbers are upper bounds (50 ms tick resolution).

Caveat: the raw_ws recorder is a second consumer of the same stream, so its receipt time is a
proxy for ours (same stream, separate socket).

Usage: uv run python scripts/audit_r8/w4_c_competition.py
"""

from __future__ import annotations

import bisect
import contextlib
import gzip
import json
import random
import sys
from collections import Counter, defaultdict
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from w4_c_common import (  # noqa: E402
    RAW_WS_DIR,
    RUN_77893,
    RUN_LATEST,
    RUN_PRE_FIX,
    fmt,
    load_run,
    pctls,
    window_at,
    windows_of,
)

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]
PREFIX = "cpc-btc-updown-5m-"


def touch_series(date: str, t_lo: float, t_hi: float) -> dict[str, tuple[list, list, list]]:
    """slug -> (recv times in s, best bid or None, best ask or None) for every raw_ws frame."""
    day0 = datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=UTC).timestamp()
    series: dict[str, list[tuple[float, float | None, float | None]]] = defaultdict(list)
    lo_ms, hi_ms = int((t_lo - 2) * 1000), int((t_hi + 2) * 1000)
    for fp in sorted((RAW_WS_DIR / f"date={date}").glob("*.jsonl.gz")):
        hour = int(fp.name.split(".")[0])
        if day0 + hour * 3600 + 3600 < t_lo or day0 + hour * 3600 > t_hi:
            continue
        with gzip.open(fp, "rt") as f:
            for line in f:
                if '"marketData"' not in line or PREFIX not in line:
                    continue
                r = json.loads(line)
                rms = r.get("recv_ms")
                if rms is None or rms < lo_ms or rms > hi_ms:
                    continue
                md = (r.get("msg") or {}).get("marketData")
                if not isinstance(md, dict):
                    continue
                slug = md.get("marketSlug", "")
                if not slug.startswith(PREFIX):
                    continue
                bids = [float(x["px"]["value"]) for x in md.get("bids") or []
                        if float(x.get("qty", 0) or 0) > 0]
                offers = [float(x["px"]["value"]) for x in md.get("offers") or []
                          if float(x.get("qty", 0) or 0) > 0]
                series[slug].append((rms / 1000.0, max(bids) if bids else None,
                                     min(offers) if offers else None))
    out = {}
    for slug, rows in series.items():
        rows.sort(key=lambda x: x[0])
        out[slug] = ([r[0] for r in rows], [r[1] for r in rows], [r[2] for r in rows])
    return out


def state_at(ts, vals, t: float):
    """Last value of a step series at or before t (None before the first frame)."""
    i = bisect.bisect_right(ts, t) - 1
    return vals[i] if i >= 0 else None


def first_after(ts, bb, ba, t0: float, side: str, px: float, t_max: float) -> float | None:
    """First raw_ws frame in (t0, t_max] where the touch on our side is better than our price."""
    for j in range(bisect.bisect_right(ts, t0), len(ts)):
        if ts[j] > t_max:
            break
        if side == "bid":
            if bb[j] is not None and bb[j] > px + 1e-9:
                return ts[j]
        elif ba[j] is not None and ba[j] < px - 1e-9:
            return ts[j]
    return None


def behind(ts, bb, ba, t: float, side: str, px: float) -> bool | None:
    """True when, at time t, the touch on our side is past our price (our quote is behind it)."""
    if side == "bid":
        b = state_at(ts, bb, t)
        return None if b is None else b > px + 1e-9
    a = state_at(ts, ba, t)
    return None if a is None else a < px - 1e-9


def cluster_ci_share(flags_by_window: dict[str, list[int]], reps: int = 2000,
                     seed: int = 11) -> tuple[float, float]:
    """Window-clustered bootstrap 95% interval for the pooled share of 1s."""
    keys = [k for k, v in flags_by_window.items() if v]
    if len(keys) < 2:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    stats = []
    for _ in range(reps):
        num = den = 0
        for _ in keys:
            v = flags_by_window[keys[rng.randrange(len(keys))]]
            num += sum(v)
            den += len(v)
        stats.append(num / den)
    stats.sort()
    return stats[int(0.025 * reps)], stats[int(0.975 * reps) - 1]


def mid_at(ts, bb, ba, t: float):
    b, a = state_at(ts, bb, t), state_at(ts, ba, t)
    return None if b is None or a is None else (b + a) / 2.0


def analyse(run_id: str) -> None:
    """Design position of our quotes vs the touch, and how far the touch moved while our create
    was in flight (book frame -> venue books it), with a faster-arrival counterfactual."""
    R = load_run(run_id)
    wins = windows_of(R["events"])
    creates = [e for e in R["events"] if e.get("kind") == "placed" and not e.get("exit")]
    venue_create = {}
    for v in R["venue"]:
        if v["method"] == "POST" and v["path"] == "/v1/orders" and v.get("status") == 200:
            with contextlib.suppress(ValueError, TypeError, AttributeError):
                venue_create[json.loads(v["resp"]).get("id")] = v
    if not creates:
        print(f"\n===== {run_id}: no placed orders =====")
        return
    ts_all = touch_series(R["date"], min(e["send_t"] for e in creates),
                          max(e["ack_t"] for e in creates) + 2)
    rows = []
    for e in creates:
        slug = window_at(wins, e["send_t"]) or ""
        if slug not in ts_all or e.get("book_t") is None or e["id"] not in venue_create:
            continue
        v = venue_create[e["id"]]
        ts, bb, ba = ts_all[slug]
        px, side = float(e["price"]), e["side"]
        arrive = v["send_t"] + 0.5 * v["ms"] / 1000.0      # ~ when the venue books the order
        touch = state_at(ts, bb, e["book_t"]) if side == "bid" else state_at(ts, ba, e["book_t"])
        m0 = mid_at(ts, bb, ba, e["book_t"])
        rows.append({"win": slug, "side": side, "px": px, "book": e["book_t"], "arrive": arrive,
                     "ack": e["ack_t"], "touch0": touch, "m0": m0, "ts": ts, "bb": bb, "ba": ba})
    n = len(rows)
    if not n:
        print(f"\n===== {run_id}: no creates with raw_ws coverage =====")
        return
    wins_n = len({r["win"] for r in rows})
    print(f"\n===== {run_id}: {n} BTC 5m creates, {wins_n} windows =====")
    print(f"  book frame -> venue books the order (ms): "
          f"{fmt(pctls([(r['arrive'] - r['book']) * 1000 for r in rows]), 0)}")
    # Design: how far behind the touch our price sat when the decision was taken (ticks of 1c).
    dist = Counter()
    for r in rows:
        if r["touch0"] is None:
            dist["no touch"] += 1
            continue
        d = round((r["touch0"] - r["px"]) / 0.01) if r["side"] == "bid" else \
            round((r["px"] - r["touch0"]) / 0.01)
        dist["at touch" if d == 0 else ("inside touch" if d < 0 else f"{d} tick behind")] += 1
    print(f"  our price vs the touch on our side at the book frame: {dict(dist)}")
    # Adverse move: the touch mid moved against our side (bids down, asks up) by >= 1c.
    def adverse(t: float, r) -> float | None:
        m = mid_at(r["ts"], r["bb"], r["ba"], t)
        if m is None or r["m0"] is None:
            return None
        return (m - r["m0"]) if r["side"] == "bid" else (r["m0"] - m)
    for cut in (0, 20, 40, 60):
        flags = defaultdict(list)
        for r in rows:
            a = adverse(r["arrive"] - cut / 1000.0, r)
            flags[r["win"]].append(1 if (a is not None and a <= -0.0099) else 0)
        nb = sum(sum(v) for v in flags.values())
        lo, hi = cluster_ci_share(flags)
        label = "as run" if cut == 0 else f"arrival {cut} ms earlier"
        print(f"  adverse mid move >= 1c by {label}: {nb}/{n} ({nb / n * 100:.0f}%, "
              f"window-clustered 95% [{lo * 100:.0f}, {hi * 100:.0f}]%)")
    # Touch churn while quoting: distinct touch changes per second in the run's windows.
    changes = 0
    span = 0.0
    for r_slug in {r["win"] for r in rows}:
        ts, bb, ba = ts_all[r_slug]
        last = None
        for j in range(len(ts)):
            cur = (bb[j], ba[j])
            if last is not None and cur != last:
                changes += 1
            last = cur
        span += (ts[-1] - ts[0]) if ts else 0.0
    if span > 0:
        print(f"  touch (best bid/ask) changes on the BTC 5m books: {changes / span:.1f} per s "
              f"over {span:.0f} s of recorded windows")
    comp = [e for e in R["competition"] if e.get("kind") == "penny"]
    if comp:
        print(f"  app penny log (its 'pennied' = touch past our price, by design when we quote "
              f"behind): n={len(comp)}, ms_after_place "
              f"{fmt(pctls([c['ms_after_place'] for c in comp]), 0)}")


def main() -> None:
    for rid in RUNS:
        analyse(rid)


if __name__ == "__main__":
    main()
