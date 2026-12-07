"""On-the-wire checks of two venue facts the docs leave open, with orders that cannot fill.

Good-till-date (plan 7.7, dead-man quotes). v1 `POST /v1/orders` takes `goodTillTime` as a
string; the response schema calls it date-time, so we send RFC 3339 UTC. The check
places a post-only bid far below the touch with an expiry `ahead_s` away and waits for
the venue to expire it: the order must leave the open list without a cancel from us,
in state ORDER_STATE_EXPIRED.

Short-side price convention (docs contradict each other: the v1 and v2 overviews say
`price.value` is always the YES price, the v1 "Buy NO" example sends the NO price).
Two post-only BUY_SHORT orders, one at 0.97 and one at 0.03, with the Up book's bid at
or above 0.05 and its ask at or below 0.95:

    price is the Up price ("yes"):  0.97 is an Up ask above the touch -> rests
                                    0.03 sells Up through the bid    -> rejected
    price is the Down price ("no"): 0.97 is Up 0.03, through the bid -> rejected
                                    0.03 is Up 0.97, above the touch -> rests

Exactly one resting decides it; the two orders differ only in price, so a rejection
for any other reason (shorts not allowed, balance) rejects both and reads
inconclusive. A fill means post-only was ignored. Worst case then: one contract at
the touch, under $1. Each resting order is cancelled at once.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from venues.pm_us.client import ApiError

FILL_TYPES = ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL")
GTD = "TIME_IN_FORCE_GOOD_TILL_DATE"
FINAL_STATES = ("ORDER_STATE_EXPIRED", "ORDER_STATE_CANCELED", "ORDER_STATE_FILLED",
                "ORDER_STATE_REJECTED")

Sleep = Callable[[float], Awaitable[None]]


def good_till_iso(t: float) -> str:
    """RFC 3339 UTC with milliseconds, e.g. 2026-12-06T23:05:00.123Z."""
    return datetime.fromtimestamp(t, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def parse_time(v: Any) -> float | None:
    """A venue timestamp (RFC 3339, nanoseconds allowed) as epoch seconds."""
    if v in (None, ""):
        return None
    if isinstance(v, int | float):
        return float(v) / (1000.0 if v > 1e11 else 1.0)
    s = str(v).strip().replace("Z", "+00:00")
    head, _, rest = s.partition(".")
    if rest:   # Python parses at most 6 fractional digits
        n = len(rest) - len(rest.lstrip("0123456789"))
        digits, tz = rest[:n], rest[n:]
        s = f"{head}.{digits[:6]}{tz}"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def limit_req(slug: str, intent: str, px: float, qty: float, *, post_only: bool = True,
              good_till: float | None = None) -> dict:
    req = {"marketSlug": slug, "intent": intent, "type": "ORDER_TYPE_LIMIT",
           "price": {"value": f"{px:.2f}", "currency": "USD"}, "quantity": qty,
           "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL", "participateDontInitiate": post_only,
           "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC"}
    if good_till is not None:
        req["tif"] = GTD
        req["goodTillTime"] = good_till_iso(good_till)
    return req


def _filled(resp: dict | None) -> bool:
    return any(e.get("type") in FILL_TYPES for e in (resp or {}).get("executions") or [])


def _qty(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


async def _place(client, req: dict) -> tuple[str | None, dict | None, str | None]:
    try:
        r = await client.create(req)
    except ApiError as e:
        return None, None, f"HTTP {e.status}: {e.body[:300]}"
    return (r or {}).get("id"), r, None


async def _open_ids(client, slug: str) -> dict[str, dict]:
    return {o.get("id"): o for o in await client.open_orders([slug])}


async def _cancel_quiet(client, oid: str, slug: str) -> str | None:
    try:
        await client.cancel(oid, slug)
    except ApiError as e:
        return f"HTTP {e.status}: {e.body[:200]}"
    return None


async def check_good_till(client, slug: str, *, px: float = 0.01, qty: float = 1.0,
                          ahead_s: float = 5.0, wait_s: float = 8.0, settle_s: float = 3.0,
                          clock: Callable[[], float] | None = None,
                          sleep: Sleep | None = None) -> dict:
    """ok True when the venue accepts goodTillTime and expires the order by itself."""
    clock = clock or (lambda: time.time())
    sleep = sleep or asyncio.sleep
    out: dict[str, Any] = {"check": "good_till_date", "ok": False, "px": px,
                           "ahead_s": ahead_s}
    t0 = clock()
    gtt = t0 + ahead_s
    req = limit_req(slug, "ORDER_INTENT_BUY_LONG", px, qty, good_till=gtt)
    out["sent"] = req["goodTillTime"]
    oid, resp, err = await _place(client, req)
    out.update(order_id=oid, create_error=err)
    if not oid:
        out["why"] = "create rejected" if err else "no order id"
        out["response"] = resp
        return out
    if _filled(resp):
        out["why"] = "far bid filled"
        out["filled"] = True
        return out
    try:
        order = await client.order(oid)
    except ApiError as e:
        order = {"error": f"HTTP {e.status}"}
    out["echo"] = {k: order.get(k) for k in ("tif", "goodTillTime", "state")}
    gone_at = None
    while clock() < gtt + wait_s:
        await sleep(0.5)
        if oid not in await _open_ids(client, slug):
            gone_at = clock()
            break
    if gone_at is None:
        out["why"] = f"still open {wait_s:g} s after its good-till time"
        out["cancel_error"] = await _cancel_quiet(client, oid, slug)
        return out
    # The order lookup lags the book: on Dec 7 the venue expired the order 2 ms after its
    # good-till time (private frame EXECUTION_TYPE_EXPIRED) while GET /v1/order 160 ms
    # later still read ORDER_STATE_NEW, leavesQuantity 1. Re-read until a final state.
    final: dict = {}
    reads = 0
    settle_until = clock() + settle_s
    while True:
        reads += 1
        try:
            final = await client.order(oid)
        except ApiError as e:
            final = {"error": f"HTTP {e.status}"}
        if final.get("state") in FINAL_STATES or clock() >= settle_until:
            break
        await sleep(0.25)
    out["state_reads"] = reads
    state = final.get("state")
    out.update(state=state, gone_after_gtt_s=round(gone_at - gtt, 3),
               cum_qty=_qty(final.get("cumQuantity")))
    if out["cum_qty"] > 0:
        out["why"] = "far bid filled"
        out["filled"] = True
        return out
    out["ok"] = state == "ORDER_STATE_EXPIRED" and gone_at >= gtt - 0.5
    if not out["ok"]:
        out["why"] = f"left the book in state {state} after {gone_at - gtt:+.2f} s"
    return out


async def _short_leg(client, slug: str, px: float, qty: float) -> dict:
    leg: dict[str, Any] = {"price": px}
    oid, resp, err = await _place(client, limit_req(slug, "ORDER_INTENT_BUY_SHORT", px, qty))
    leg.update(order_id=oid, error=err)
    if _filled(resp):
        leg["result"] = "filled"
    elif oid and oid in (opens := await _open_ids(client, slug)):
        leg["result"] = "rests"
        o = opens[oid]
        leg["echo"] = {k: o.get(k) for k in ("intent", "price", "side", "outcomeSide",
                                             "action", "leavesQuantity")}
        leg["cancel_error"] = await _cancel_quiet(client, oid, slug)
    else:
        leg["result"] = "rejected"
        if oid:   # accepted then gone: read why (and catch a fill the response missed)
            try:
                o = await client.order(oid)
            except ApiError:
                o = {}
            leg["state"] = o.get("state")
            if _qty(o.get("cumQuantity")) > 0:
                leg["result"] = "filled"
        txt = (err or json.dumps(resp or {}))
        leg["text"] = txt[:300]
    return leg


async def check_short_convention(client, slug: str, bid: float | None, ask: float | None,
                                 *, qty: float = 1.0, hi: float = 0.97, lo: float = 0.03
                                 ) -> dict:
    """convention: "yes", "no", "post_only_failed" or "inconclusive" (with why)."""
    out: dict[str, Any] = {"check": "short_price_convention", "top": (bid, ask),
                           "convention": "inconclusive"}
    if bid is None or ask is None or not (lo < bid and ask < hi and bid >= 0.05
                                          and ask <= 0.95):
        out["why"] = f"book unsuitable: bid {bid} ask {ask}"
        return out
    a = await _short_leg(client, slug, hi, qty)
    b = await _short_leg(client, slug, lo, qty)
    out["legs"] = [a, b]
    ra, rb = a["result"], b["result"]
    if "filled" in (ra, rb):
        out["convention"] = "post_only_failed"
        out["why"] = "a post-only short through the touch filled"
    elif ra == "rests" and rb == "rejected":
        out["convention"] = "yes"
    elif ra == "rejected" and rb == "rests":
        out["convention"] = "no"
    else:
        out["why"] = f"0.97 {ra}, 0.03 {rb}"
    out["cancel_errors"] = [x for x in (a.get("cancel_error"), b.get("cancel_error")) if x]
    return out
