"""W4-4 (c): duplicate cancels and the REST-versus-private lag that causes them.

For each run: second cancels of an order we had already cancelled; for those, whether the private
WS already showed a terminal state before the second send, and whether the REST order record
(GET /v1/order/{id}) still said open between our first ack and the second send. Also the lag of
the terminal state on each stream after our cancel (private frame vs REST record vs open listing).

Mechanism (strategy/live/app.py): _gone keeps a non-terminal REST record tracked (about line 905);
_act resets cancel_acked after cancel_retry_s = 1.0 s (line 1723) and re-cancels a tracked order.

Usage: uv run python scripts/audit_r8/w4_c_dup_cancel.py
"""

from __future__ import annotations

import contextlib
import json
import re
import sys
from collections import defaultdict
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
)

RUNS = [RUN_LATEST, RUN_PRE_FIX, RUN_77893]
OPEN_STATES = ("_NEW", "_OPEN", "_PARTIALLY_FILLED", "_PENDING")


def analyse(run_id: str) -> None:
    R = load_run(run_id)
    cancels = [e for e in R["events"] if e.get("kind") == "canceled"]
    by_id: dict[str, list[dict]] = defaultdict(list)
    for c in cancels:
        by_id[c["id"]].append(c)
    priv = priv_order_frames(R["priv"])
    rest: dict[str, list[tuple[float, str]]] = defaultdict(list)
    listing: list[tuple[float, set[str]]] = []
    for v in R["venue"]:
        if v["method"] == "GET" and v["path"].startswith("/v1/order/") and v["status"] == 200:
            st = re.findall(r'"state":"(\w+)"', v["resp"] or "")
            rest[v["path"].split("/")[3]].append((v["send_t"], st[0] if st else ""))
        elif v["method"] == "GET" and v["path"] == "/v1/orders/open" and v["status"] == 200:
            with contextlib.suppress(ValueError, KeyError, TypeError):
                listing.append((v["send_t"], {o["id"] for o in json.loads(v["resp"])["orders"]}))

    dups = {k: sorted(v, key=lambda x: x["send_t"]) for k, v in by_id.items() if len(v) > 1}
    n_dup = len(dups)
    priv_first = rest_open = 0
    gaps = []
    for oid, cs in dups.items():
        second = cs[1]["send_t"]
        gaps.append((second - cs[0]["t"]) * 1000)
        if any("CANCEL" in st and t <= second for t, st, _ in priv.get(oid, [])):
            priv_first += 1
        if any(t_ >= cs[0]["t"] and t_ <= second and s.endswith(OPEN_STATES)
               for t_, s in rest.get(oid, [])):
            rest_open += 1
    print(f"\n===== {run_id}: {len(cancels)} cancels, {n_dup} orders cancelled twice "
          f"({sum(len(v) - 1 for v in dups.values())} extra sends) =====")
    if n_dup:
        print(f"  second cancel after the first ack (ms): {fmt(pctls(gaps), 0)}")
        print(f"  private CANCELED already received before the second send: {priv_first}/{n_dup}")
        print(f"  REST order record still open between the first ack and the second send: "
              f"{rest_open}/{n_dup}")

    # Lag of each stream's terminal view after our cancel send.
    priv_lag, rest_lag, list_lag = [], [], []
    for c in cancels:
        oid = c["id"]
        t_priv = [t for t, st, _ in priv.get(oid, []) if "CANCEL" in st and t >= c["send_t"]]
        if t_priv:
            priv_lag.append((t_priv[0] - c["send_t"]) * 1000)
        t_rest = [t for t, s in rest.get(oid, []) if t >= c["send_t"] and "CANCEL" in s]
        if t_rest:
            rest_lag.append((t_rest[0] - c["send_t"]) * 1000)
        t_list = [t for t, ids in listing if t >= c["send_t"] and oid not in ids]
        if t_list:
            list_lag.append((t_list[0] - c["send_t"]) * 1000)
    print(f"  terminal view after our cancel send (ms): private frame {fmt(pctls(priv_lag), 0)}"
          f" | REST order record {fmt(pctls(rest_lag), 0)}"
          f" | open listing (first read without it) {fmt(pctls(list_lag), 0)}")


def main() -> None:
    for rid in RUNS:
        analyse(rid)


if __name__ == "__main__":
    main()
