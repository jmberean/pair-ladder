"""Polymarket US plumbing probes (plan Phase 0, B3: "tiny test orders").

`check` is read-only: market discovery, book, balances, positions, open orders.

`probe` places post-only orders on the current BTC Up/Down window, all priced so they
cannot fill except the cross test, which checks that post-only rejects:

  1. preview a far bid                      (does preview work, what does it echo)
  2. place a far bid, read it back          (ack latency, order state, balance fields)
  3. modify its price                       (does the id survive a cancel-replace)
  4. cancel it                              (state after cancel)
  5. post-only bid at the best ask          (must be rejected, not filled)
  6. post-only BUY_SHORT at 0.97            (short-side price convention: rests -> the
                                             price is the Up price; rejected as crossing
                                             -> the price is the Down price)
  7. cancel-all for the market              (nothing left open)
  8. private WebSocket                      (which events arrived, and how fast)

Worst case if post-only were ignored: one contract at the ask, under $1.
"""

from __future__ import annotations

import asyncio
import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from risk.guard import Guard
from venues.pm_us.account import net_up, usd_cash
from venues.pm_us.client import ApiError, UsClient
from venues.pm_us.markets import Window, current_window, top_of_book, updown_windows
from venues.pm_us.ws import PrivateStream


@dataclass
class Step:
    name: str
    ok: bool | None = None
    ms: float | None = None
    detail: Any = None


@dataclass
class Report:
    started: float = field(default_factory=time.time)
    market: str | None = None
    steps: list[Step] = field(default_factory=list)
    findings: dict[str, Any] = field(default_factory=dict)

    def step(self, name: str) -> Step:
        s = Step(name)
        self.steps.append(s)
        return s

    def save(self, root: Path) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        p = root / f"probe_{int(self.started)}.json"
        p.write_text(json.dumps(asdict(self), indent=2, default=str))
        return p


async def find_window(client: UsClient, asset: str, horizon: str, min_left: float
                      ) -> Window | None:
    ms = await client.markets(categories="crypto", active=True, closed=False)
    ws = updown_windows(ms, asset, horizon)
    now = time.time()
    w = current_window(ws, now)
    if w and w.seconds_left(now) >= min_left:
        return w
    nxt = [x for x in ws if x.start > now]
    return nxt[0] if nxt else None


async def check(client: UsClient, asset: str, horizon: str) -> dict:
    out: dict[str, Any] = {}
    w = await find_window(client, asset, horizon, 0)
    out["window"] = None if w is None else {
        "slug": w.slug, "start": w.start, "end": w.end, "tick": w.tick,
        "min_qty": w.min_qty, "fee_coefficient": w.fee_coefficient}
    if w:
        out["top"] = top_of_book(await client.book(w.slug))
    if client.signer is not None:
        out["balances"] = await client.balances()
        out["positions"] = await client.positions()
        out["open_orders"] = await client.open_orders()
        out["recent_activity"] = (await client.activities(limit=5))
    out["calls"] = [{"method": m, "path": p, "status": s, "ms": round(ms, 1)}
                    for m, p, s, ms in client.log.calls]
    return out


async def _sync(client: UsClient, guard: Guard, slug: str) -> tuple[list[dict], dict]:
    bal = await client.balances()
    oo = await client.open_orders([slug])
    guard.sync(usd_cash(bal), oo, net_up(await client.positions()))
    return oo, bal[0] if bal else {}


def _req(slug: str, intent: str, px: float, qty: float) -> dict:
    return {"marketSlug": slug, "intent": intent, "type": "ORDER_TYPE_LIMIT",
            "price": {"value": f"{px:.2f}", "currency": "USD"}, "quantity": qty,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL", "participateDontInitiate": True,
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC"}


async def _timed(coro) -> tuple[Any, float, Exception | None]:
    t0 = time.perf_counter()
    try:
        r = await coro
        return r, (time.perf_counter() - t0) * 1000, None
    except ApiError as e:
        return None, (time.perf_counter() - t0) * 1000, e


async def probe(client: UsClient, guard: Guard, cfg: dict, out_dir: Path) -> Report:
    rep = Report()
    m, pr = cfg["maker"], cfg["probe"]
    qty, far = float(pr["contracts"]), float(pr["far_bid"])
    w = await find_window(client, m["asset"], m["horizon"], 120)
    if w is None:
        rep.findings["abort"] = "no BTC Up/Down window with 120 s left"
        rep.save(out_dir)
        return rep
    slug = rep.market = w.slug
    assert client.signer is not None
    async with PrivateStream(client.s.ws_base, client.signer, [slug]) as stream:
        try:
            await _run_steps(client, guard, rep, slug, qty, far)
        finally:
            s = rep.step("cancel_all (cleanup)")
            ids, s.ms, err = await _timed(client.cancel_all([slug]))
            left = await client.open_orders([slug])
            s.ok, s.detail = err is None and not left, {
                "canceled": ids, "still_open": left, "error": str(err) if err else None}
            await _ws_settle(stream)
        rep.findings["ws_error"] = stream.error
        rep.findings["ws_heartbeats"] = stream.heartbeats
        rep.findings["ws_messages"] = [{"t": t, "msg": msg} for t, msg in stream.messages]
        for st in rep.steps:
            oid = (st.detail or {}).get("order_id") if isinstance(st.detail, dict) else None
            if oid:
                seen = stream.mentions(oid)
                st.detail["ws_events"] = len(seen)
    _, bal_end = await _sync(client, guard, slug)
    rep.findings["balance_end"] = bal_end
    rep.findings["calls"] = [{"method": a, "path": b, "status": c, "ms": round(d, 1)}
                             for a, b, c, d in client.log.calls]
    rep.save(out_dir)
    return rep


async def _ws_settle(stream: PrivateStream) -> None:
    await asyncio.sleep(2.0)  # let trailing order events arrive


async def _run_steps(client: UsClient, guard: Guard, rep: Report, slug: str, qty: float,
                     far: float) -> None:
    oo, bal0 = await _sync(client, guard, slug)
    rep.findings["balance_start"] = bal0
    rep.findings["open_orders_start"] = oo
    bid, ask = top_of_book(await client.book(slug))
    rep.findings["top"] = (bid, ask)
    if bid is None or ask is None or bid < 0.05 or ask > 0.95 or far >= bid:
        rep.findings["abort"] = f"book unsuitable for probes: bid {bid} ask {ask}"
        return

    s = rep.step("preview far bid")
    r, s.ms, err = await _timed(client.preview(_req(slug, "ORDER_INTENT_BUY_LONG", far, qty)))
    s.ok, s.detail = err is None, {"response": r, "error": str(err) if err else None}

    s = rep.step("create far bid")
    req = _req(slug, "ORDER_INTENT_BUY_LONG", far, qty)
    r, s.ms, err = await _timed(client.create(req))
    oid = (r or {}).get("id")
    s.ok = err is None and bool(oid)
    s.detail = {"order_id": oid, "response": r, "error": str(err) if err else None}
    if not oid:
        return
    s = rep.step("read back")
    order = await client.order(oid)
    oo, bal1 = await _sync(client, guard, slug)
    s.ok = any(o.get("id") == oid for o in oo)
    s.detail = {"order_id": oid, "order": order, "balance_after_rest": bal1}

    s = rep.step("modify price")
    mreq = {"marketSlug": slug, "price": {"value": f"{far + 0.01:.2f}", "currency": "USD"},
            "quantity": qty, "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "participateDontInitiate": True}
    guard.pending.clear()
    _, s.ms, err = await _timed(client.modify(oid, mreq, "ORDER_INTENT_BUY_LONG"))
    oo, _ = await _sync(client, guard, slug)
    ids = [o.get("id") for o in oo]
    s.ok = err is None and len(oo) == 1
    s.detail = {"order_id": oid, "open_after": oo, "id_kept": oid in ids,
                "error": str(err) if err else None}
    live_id = ids[0] if ids else oid

    s = rep.step("cancel")
    _, s.ms, err = await _timed(client.cancel(live_id, slug))
    order = await client.order(live_id)
    oo, _ = await _sync(client, guard, slug)
    s.ok = err is None and not oo
    s.detail = {"order_id": live_id, "state": order.get("state"),
                "error": str(err) if err else None}

    s = rep.step("post-only at best ask (must reject)")
    bid, ask = top_of_book(await client.book(slug))
    r, s.ms, err = await _timed(client.create(_req(slug, "ORDER_INTENT_BUY_LONG", ask, qty)))
    execs = (r or {}).get("executions") or []
    filled = any(e.get("type") in ("EXECUTION_TYPE_FILL", "EXECUTION_TYPE_PARTIAL_FILL")
                 for e in execs)
    s.ok = not filled
    s.detail = {"order_id": (r or {}).get("id"), "ask": ask, "response": r,
                "error": str(err) if err else None, "filled": filled}
    rep.findings["post_only_honoured"] = not filled
    await _sync(client, guard, slug)
    if filled:
        rep.findings["abort"] = "post-only was not honoured; convention test skipped"
        return

    s = rep.step("BUY_SHORT post-only at 0.97 (price convention)")
    bid, ask = top_of_book(await client.book(slug))
    r, s.ms, err = await _timed(client.create(_req(slug, "ORDER_INTENT_BUY_SHORT", 0.97, qty)))
    oid = (r or {}).get("id")
    oo, _ = await _sync(client, guard, slug)
    rests = any(o.get("id") == oid for o in oo) if oid else False
    txt = (str(err) if err else json.dumps(r)).upper()
    crossed = "CROSS" in txt or "PARTICIPATE" in txt or "POST_ONLY" in txt
    conv = "yes" if rests else ("no" if crossed else "inconclusive")
    s.ok = conv != "inconclusive"
    s.detail = {"order_id": oid, "top": (bid, ask), "rests": rests, "response": r,
                "open_after": oo, "error": str(err) if err else None, "convention": conv}
    rep.findings["short_price_convention"] = conv
