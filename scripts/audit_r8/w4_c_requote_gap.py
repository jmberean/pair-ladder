"""W4-5 (c): how long a side stays unquoted after a requote, and which gate holds it.

For each requote cancel (our cancel acked, reason "requote"), the next create on the same side:
  gap       : next create's send minus the cancel's ack (s). No create within 10 s: counted apart.
  cooldown  : the last create on that side before the ack was at L; the cooldown ends at L + 1.5
              (config/live_us.toml min_requote_ms = 1500, app.py _act). A create that lands at
              that end is "cooldown-bound".
  settle    : the cancelled order holds the side ("settling", app.py _act ~1723-1726) until a
              reconcile drops it (app.py _recon_read -> _drop). Creates after the cooldown end are
              "settle-bound" (or free if the cooldown had already ended at the ack).

Usage: uv run python scripts/audit_r8/w4_c_requote_gap.py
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
)

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]
COOLDOWN_S = 1.5


def analyse(run_id: str) -> None:
    R = load_run(run_id)
    creates = [e for e in R["events"] if e.get("kind") == "placed" and not e.get("exit")]
    by_side: dict[str, list[float]] = defaultdict(list)
    for c in creates:
        by_side[c["side"]].append(c["send_t"])
    for v in by_side.values():
        v.sort()
    gaps: list[float] = []
    cls: Counter = Counter()
    none_10s = 0
    for c in R["events"]:
        if c.get("kind") != "canceled" or c.get("why") != "requote":
            continue
        xs = by_side.get(c["side"], [])
        i = bisect.bisect_right(xs, c["t"])
        if i >= len(xs) or xs[i] - c["t"] > 10:
            none_10s += 1
            continue
        nxt = xs[i]
        gaps.append(nxt - c["t"])
        prev = bisect.bisect_right(xs, c["t"]) - 1
        cool_end = xs[prev] + COOLDOWN_S if prev >= 0 else None
        if cool_end is not None and cool_end > c["t"] and abs(nxt - cool_end) < 0.1:
            cls["cooldown-bound"] += 1
        elif cool_end is not None and cool_end > c["t"] and nxt > cool_end + 0.1:
            cls["settle-bound (after cooldown end)"] += 1
        else:
            cls["cooldown already over at ack (settle or free)"] += 1
    n_req = len(gaps) + none_10s
    print(f"\n===== {run_id}: {n_req} requote cancels; {len(gaps)} with a create on the same "
          f"side within 10 s =====")
    print(f"  gap cancel ack -> next create (s): {fmt(pctls(gaps), 2)}; "
          f"share > 1 s: {sum(1 for g in gaps if g > 1) / max(len(gaps), 1) * 100:.0f}%")
    print(f"  gate: {dict(cls)}")


def main() -> None:
    for rid in RUNS:
        analyse(rid)


if __name__ == "__main__":
    main()
