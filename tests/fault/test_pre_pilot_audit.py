"""Inverted drills for the pre-pilot audit (docs/results/pre_pilot_audit.md).

Every blocker (B1-B6) and high-severity runtime item (3.1, 3.3, 3.4, 3.5, 3.6) is drilled on
the `tests/fault` harness: each test proves the fix holds rather than the pre-fix defect."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import time
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from ledger.export import trading_day
from risk.anchor import AnchorError, DayAnchor
from risk.guard import Caps, Guard
from strategy.live.app import LiveApp
from strategy.live.capture import DurableLog
from strategy.live.params import LiveParams
from strategy.mvp_maker import EventLog
from tests.fault.conftest import (
    ASSET,
    BASE,
    HORIZON,
    STEP,
    FakeFeed,
    FakeStream,
    K,
    build,
    start_for,
    window_doc,
)
from venues.pm_us.auth import Signer
from venues.pm_us.books import VenueBooks
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient, UsSettings
from venues.pm_us.markets import SLUG_PREFIX, slug_for
from venues.pm_us.sanitize import Scrubber

K9 = "k9_reconciliation"
K11 = "k11_balance"


def _first_bid(rig) -> dict:
    return next(o for o in rig.venue.orders if o["intent"] == "ORDER_INTENT_BUY_LONG")


def _stop_after_ticks(app: LiveApp, n: int, on_tick=None) -> None:
    """Run `n` ticks inside `app.run()` and then request a clean stop."""
    real_tick = app.tick
    seen = {"n": 0}

    async def wrapped(now: float) -> None:
        seen["n"] += 1
        await real_tick(now)
        if on_tick is not None:
            on_tick(seen["n"])
        if seen["n"] >= n:
            app.stop_request = True

    app.tick = wrapped


# ---- B1: fill and cancel race ---------------------------------------------------------------

def test_b1_drill_a_cancel_200_after_fill_reconciles_via_order_lookup_without_k9(rig):
    """B1 Drill A (inverted): a requote cancel of an already-filled order returns HTTP 200.
    The order stays tracked with `cancel_acked` until the next tick reconciles via
    `c.order(oid)`, books one non-ghost fill with `cancel_race=True`, and keeps K9 armed."""
    rig.quote()
    slug = rig.slug()
    oid = _first_bid(rig)["id"]
    rig.venue.fill(oid)

    # Next tick triggers a requote cancel (200 OK): order must remain tracked until reconcile.
    rig.advance(0.2)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()
    assert oid in rig.app.orders
    assert rig.app.orders[oid].cancel_acked is not None
    assert oid not in rig.app.cancelled
    assert rig.app.stats["fills"] == 0
    assert rig.venue.reads["order"] == 0

    # Immediate next tick reconciles via c.order(oid) and books the fill cleanly.
    rig.advance(0.2)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()
    assert rig.venue.reads["order"] >= 1
    assert rig.app.stats["fills"] == 1
    assert rig.app.q[slug] == 1.0
    assert rig.switch(K9)["state"] == "armed"
    fill = rig.app.fills[0]
    assert fill.t_src != "ghost"
    assert fill.rec is not None and fill.rec["cancel_race"] is True

    # Run through a full 60+ s cadence to confirm no ghost fill or late K9 latch.
    for _ in range(330):
        rig.advance(0.2)
        rig.frame(bid=0.70, ask=0.71)
        rig.tick()
    assert rig.app.stats["fills"] == 1
    assert rig.switch(K9)["state"] == "armed"
    assert rig.app.q[slug] == 1.0


@pytest.mark.parametrize("status", [400, 404])
def test_b1_drill_b_cancel_refused_4xx_avoids_cancel_storm_and_reconciles_fill(rig, status):
    """B1 Drill B (inverted): a refused cancel (HTTP 400 or 404) of an already-filled order
    sends at most one cancel across 80+ fast ticks, keeps K9 armed, and books the fill."""
    rig.quote()
    slug = rig.slug()
    oid = _first_bid(rig)["id"]
    rig.venue.fill(oid)

    real_cancel = rig.venue.cancel
    cancels_for_oid: list[str] = []

    async def cancel(order_id: str, market_slug: str) -> None:
        if order_id == oid:
            cancels_for_oid.append(order_id)
        if not any(x["id"] == order_id for x in rig.venue.orders):
            raise ApiError(status, '{"message":"order not open"}', f"/v1/order/{order_id}/cancel")
        await real_cancel(order_id, market_slug)

    rig.venue.cancel = cancel
    for _ in range(85):
        rig.advance(0.05)
        rig.frame(bid=0.70, ask=0.71)
        rig.tick()

    assert len(cancels_for_oid) <= 1
    assert rig.switch(K9)["state"] == "armed"
    assert rig.app.stats["fills"] == 1
    assert rig.app.q[slug] == 1.0
    assert rig.app.fills[0].t_src != "ghost"
    assert rig.app.fills[0].rec is not None and rig.app.fills[0].rec["cancel_race"] is True


# ---- B2: persistent day loss anchor ---------------------------------------------------------

def test_b2_two_run_drill_persisted_day_anchor_blocks_creates_and_rejects_corrupt(
    tmp_path: Path, monkeypatch,
):
    """B2 Two-run drill: Run 1 loses $9.50 with DayAnchor; Run 2 on the same anchor and lower
    balance has every create blocked by the guard ('loss budget') and matches `_day_cash`.
    A corrupt anchor file fails closed with AnchorError."""
    clock = [BASE + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    anchor_path = tmp_path / "day_anchor.json"

    # Run 1: lose exactly $9.50 across three settled windows (under the $5/window limit).
    rig1 = build(
        tmp_path / "run1", clock,
        params=LiveParams(size=5.0, l_w_usd=5.0, l_d_usd=15.0),
        anchor=DayAnchor(anchor_path),
    )
    rig1.feed.level = K * (1 + 2e-3)
    losses = [(5.0, 0.76), (5.0, 0.76), (2.5, 0.76)]  # 3.80 + 3.80 + 1.90 = $9.50
    for idx, (sz, bid_px) in enumerate(losses):
        if idx > 0:
            prev_slug = rig1.slug()
            end = start_for(prev_slug) + STEP
            rig1.clock[0] = end + 1.0
            rig1.frame(bid=bid_px, ask=round(bid_px + 0.01, 2))
            rig1.tick()  # rolls window and cancels old resting orders
            rig1.clock[0] = end + 21.0
            rig1.venue.settle(prev_slug, up_won=False, lag=False)
            rig1.frame(bid=bid_px, ask=round(bid_px + 0.01, 2))
            rig1.tick()  # settles previous window
            rig1.app.p = replace(rig1.app.p, size=sz)
            rig1.advance(5.1)  # fresh reconcile syncs guard with empty open orders
        rig1.frame(bid=bid_px, ask=round(bid_px + 0.01, 2))
        rig1.tick()
        assert rig1.venue.orders, rig1.app.decision.reason
        rig1.venue.fill(rig1.venue.orders[0]["id"])
        rig1.advance(5.1)
        rig1.frame(bid=bid_px, ask=round(bid_px + 0.01, 2))
        rig1.tick()

    last_slug = rig1.slug()
    end = start_for(last_slug) + STEP
    rig1.clock[0] = end + 1.0
    rig1.frame(bid=0.74, ask=0.75)
    rig1.tick()
    rig1.clock[0] = end + 21.0
    rig1.venue.settle(last_slug, up_won=False, lag=False)
    rig1.frame(bid=0.74, ask=0.75)
    rig1.tick()
    assert rig1.venue.cash == pytest.approx(25.50)
    assert rig1.app._day_cash == pytest.approx(35.0)
    assert rig1.guard.loss_used() == pytest.approx(9.50)

    # Run 2: fresh process, same DayAnchor, updated venue cash ($25.50).
    rig2 = build(
        tmp_path / "run2", clock,
        params=LiveParams(size=1.0),
        anchor=DayAnchor(anchor_path),
    )
    rig2.venue.cash = 25.50
    for _ in range(3):
        rig2.advance(0.2)
        rig2.frame(bid=0.74, ask=0.75)
        rig2.tick()

    day = trading_day(clock[0])
    assert rig2.app._day_cash == pytest.approx(DayAnchor(anchor_path).get(day))
    assert rig2.app._day_cash == pytest.approx(35.0)
    assert rig2.guard.start_cash == pytest.approx(35.0)
    assert rig2.venue.created == [] and rig2.venue.orders == []
    assert rig2.app.stats["guard_blocked"] >= 1
    blocked_ev = [e for e in rig2.app.recent if e["kind"] == "guard_blocked"]
    assert blocked_ev and all("loss budget" in e["why"] for e in blocked_ev)

    # Corrupt anchor file must fail closed on startup / tick.
    bad_path = tmp_path / "corrupt_anchor.json"
    bad_path.write_bytes(b"{not valid json")
    rig3 = build(tmp_path / "run3", clock, anchor=DayAnchor(bad_path))
    rig3.frame()
    with pytest.raises(AnchorError):
        rig3.tick()
    with pytest.raises(AnchorError):
        asyncio.run(rig3.app.run(duration_s=None))


# ---- B3: exact-horizon markouts & private trigger -------------------------------------------

def test_b3_exact_horizon_markout_and_estimated_exclusion_from_breaker(tmp_path: Path, rigs):
    """B3 markout drill: a fill at t detected late at t + 4 uses mid(t + 1), NOT mid(t + 4),
    with `at_h=True`; an 'estimated' fill's bad 5 s markout never trips `risk.on_markout`."""
    rig = rigs()
    cap = DurableLog(tmp_path / "cap", "RUN-B3", scrubber=Scrubber())
    rig.app.capture = cap
    rig.quote()
    oid = _first_bid(rig)["id"]
    fill_px = float(_first_bid(rig)["price"]["value"])

    # Fill lands at t; private frame stamps t_fill without ticking yet so reconcile waits to t+4.
    rig.advance(0.5)
    t_fill = rig.now
    rig.venue.fill(oid)
    rig.app.on_private_frame(t_fill, json.dumps({"order": {"id": oid, "cumQuantity": "1.0"}}))

    # t + 1: mid = 0.785; t + 4: mid = 0.605.
    rig.clock[0] = t_fill + 1.0
    rig.frame(bid=0.78, ask=0.79)
    rig.clock[0] = t_fill + 4.0
    rig.frame(bid=0.60, ask=0.61)
    rig.tick()
    cap.close()

    assert rig.app.stats["fills"] == 1
    f = rig.app.fills[0]
    assert f.t_src == "private"
    assert f.marks["1"] == pytest.approx(round(100 * (0.785 - fill_px), 3))
    assert f.marks["1"] != pytest.approx(round(100 * (0.605 - fill_px), 3))
    mark_events = [e for e in rig.app.recent if e["kind"] == "markout" and e["horizon"] == 1]
    assert mark_events and mark_events[0]["at_h"] is True
    fill_rows = [
        json.loads(line)
        for p in sorted((tmp_path / "cap").glob("fills_*.jsonl"))
        for line in p.read_text().splitlines()
        if line.strip()
    ]
    mark_rows = [r for r in fill_rows if r["kind"] == "mark" and r["h"] == "1"]
    assert mark_rows and mark_rows[0]["at_h"] is True

    # Separate rig: an 'estimated' fill with a deeply adverse 5 s markout must NOT trip breaker.
    est_rig = build(
        tmp_path / "est", [BASE + 100.0],
        params=LiveParams(markout_n=1, markout_breaker_c=-1.0),
    )
    est_rig.quote()
    est_oid = _first_bid(est_rig)["id"]
    est_rig.venue.fill(est_oid)
    est_rig.advance(5.1)
    est_rig.frame(bid=0.40, ask=0.41)
    est_rig.tick()
    assert est_rig.app.fills[0].t_src == "estimated"
    est_rig.advance(3.0)
    est_rig.frame(bid=0.40, ask=0.41)
    est_rig.tick()
    assert est_rig.app.fills[0].markout_c < -1.0
    assert est_rig.app.risk.paused(est_rig.now) is None
    assert len(est_rig.app.risk.markouts) == 0


def test_b3_private_frame_for_tracked_order_triggers_immediate_reconcile(rig):
    """B3 private trigger: `on_private_frame` naming a tracked order causes the very next tick
    (< 5 s) to call `open_orders` and book the fill with `t_src == 'private'`."""
    rig.quote()
    slug = rig.slug()
    oid = _first_bid(rig)["id"]
    oo_before = rig.venue.reads["open_orders"]

    # Frame mentioning an untracked id does not trigger reconcile.
    rig.app.on_private_frame(
        rig.now, json.dumps({"order": {"id": "unrelated", "cumQuantity": "1"}})
    )
    assert rig.app._force_reconcile is False

    rig.advance(0.1)
    rig.venue.fill(oid)
    rig.app.on_private_frame(rig.now, json.dumps({"order": {"id": oid, "cumQuantity": "1"}}))
    assert rig.app._force_reconcile is True

    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    assert rig.venue.reads["open_orders"] == oo_before + 1
    assert rig.app.stats["fills"] == 1
    assert rig.app.fills[-1].t_src == "private"
    assert rig.app.q[slug] == 1.0
    assert rig.switch(K9)["state"] == "armed"


# ---- B4: listing lag and wire 500 ----------------------------------------------------------

def test_b4_drill_g_listing_lag_keeps_live_order_tracked_without_k9_or_duplicate(rig):
    """B4 Drill G (inverted): `open_orders` returns `[]` once while `c.order(oid)` reports
    `ORDER_STATE_NEW, cumQuantity="0"`. The order remains tracked, K9 stays armed, and no
    duplicate quote is placed."""
    rig.quote()
    oid = _first_bid(rig)["id"]
    real_oo = rig.venue.open_orders
    calls = {"n": 0}

    async def lagging_oo(slugs=None):
        res = await real_oo(slugs)
        calls["n"] += 1
        return [] if calls["n"] == 1 else res

    rig.venue.open_orders = lagging_oo
    rig.advance(5.1)
    rig.frame()
    rig.tick()

    assert calls["n"] == 1
    assert rig.venue.reads["order"] >= 1
    assert oid in rig.app.orders
    assert rig.switch(K9)["state"] == "armed"
    assert len(rig.venue.created) == 1

    # Subsequent ticks (including the next normal open_orders listing) stay clean.
    for _ in range(30):
        rig.advance(0.2)
        rig.frame()
        rig.tick()
    assert oid in rig.app.orders
    assert rig.switch(K9)["state"] == "armed"
    assert len(rig.venue.created) == 1
    assert len(rig.venue.orders) == 1


def test_b4_drill_c_wire_500_via_us_client_raises_unknown_shuts_down_and_restart_reconciles(
    tmp_path: Path, monkeypatch,
):
    """B4 Drill C (inverted): a real `UsClient` + `MockTransport` returning HTTP 500 after placing
    the order raises `OrderStateUnknown`, `run()` stops cleanly and `_shutdown` cancels it, and
    a fresh restart reconciles open orders before sending any create."""
    clock = [BASE + 100.0]
    monkeypatch.setattr(time, "time", lambda: clock[0])

    venue_orders: list[dict] = []
    venue_docs: dict[str, dict] = {}
    http_trace: list[tuple[str, str]] = []
    create_n = {"k": 0}
    order_seq = {"n": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        http_trace.append((req.method, path))
        if path == "/v1/account/balances":
            return httpx.Response(
                200, json={"balances": [{"currency": "USD", "currentBalance": 35.0}]}
            )
        if path.startswith("/v1/market/slug/"):
            slug = path.rsplit("/", 1)[-1]
            start = start_for(slug)
            return httpx.Response(200, json={"market": window_doc(slug, start)})
        if path == "/v1/orders/open":
            slugs = req.url.params.get_list("slugs")
            out = [o for o in venue_orders if not slugs or o["marketSlug"] in slugs]
            return httpx.Response(200, json={"orders": out})
        if path == "/v1/portfolio/positions":
            return httpx.Response(200, json={"positions": {}, "eof": True})
        if path.startswith("/v1/order/"):
            oid = path.rsplit("/", 1)[-1]
            return httpx.Response(200, json={"order": venue_docs.get(oid, {})})
        if path == "/v1/orders":
            create_n["k"] += 1
            order_seq["n"] += 1
            oid = f"wire-o{order_seq['n']}"
            body = json.loads(req.content)
            order = {
                "id": oid,
                "marketSlug": body["marketSlug"],
                "intent": body["intent"],
                "price": body["price"],
                "quantity": body["quantity"],
                "leavesQuantity": body["quantity"],
                "postOnly": body["participateDontInitiate"],
                "tif": body["tif"],
            }
            venue_orders.append(order)
            venue_docs[oid] = {"id": oid, "state": "ORDER_STATE_NEW", "cumQuantity": "0"}
            if create_n["k"] == 1:
                return httpx.Response(500, json={"message": "internal after place"})
            return httpx.Response(200, json={"id": oid})
        if path == "/v1/orders/open/cancel":
            body = json.loads(req.content) if req.content else {}
            slugs = body.get("slugs") or []
            cancelled = [o["id"] for o in venue_orders if not slugs or o["marketSlug"] in slugs]
            venue_orders[:] = [o for o in venue_orders if o["id"] not in set(cancelled)]
            for cid in cancelled:
                if cid in venue_docs:
                    venue_docs[cid]["state"] = "ORDER_STATE_CANCELED"
            return httpx.Response(200, json={"canceledOrderIds": cancelled})
        raise AssertionError(f"unexpected request {req.method} {path}")

    settings = UsSettings("https://api.test", "https://gw.test", "wss://ws.test",
                          1000.0, 4, 5.0, 0, "test")
    signer = Signer.from_secret("kid", base64.b64encode(bytes(range(32))).decode())
    params = replace(LiveParams(), require_gtd=False)

    def make_live_app(name: str, client: UsClient) -> tuple[LiveApp, VenueBooks]:
        caps = Caps(10.0, 5.0, 10.0, 4, (SLUG_PREFIX["btc"],), tmp_path / name / "KILL")
        guard = Guard(caps, "unverified")
        client.guard_check = guard.check
        books = VenueBooks()
        feed = FakeFeed(clock)
        app = LiveApp(
            client, guard, params, "unverified", EventLog(tmp_path / name / "ev"),
            feed, books, FakeStream(), clock_probe=lambda: (0.0, 0.1),
        )
        app.gtd_checked = app.conv_checked = True
        slug = slug_for(ASSET, HORIZON, BASE)
        books.on_frame(int(clock[0] * 1000), {
            "marketData": {
                "marketSlug": slug,
                "state": "MARKET_STATE_OPEN",
                "bids": [{"px": {"value": "0.74"}, "qty": "300"}],
                "offers": [{"px": {"value": "0.75"}, "qty": "300"}],
            }
        })
        return app, books

    async def exercise() -> tuple[LiveApp, LiveApp, int]:
        client = UsClient(settings, signer, transport=httpx.MockTransport(handler))
        async with client:
            app1, _ = make_live_app("run1", client)
            with pytest.raises(OrderStateUnknown):
                await asyncio.wait_for(app1.run(duration_s=None), 5.0)
            # Run 1 placed once, shut down cleanly, and cancelled the orphaned venue order.
            assert create_n["k"] == 1
            assert venue_orders == []
            assert app1.shutdown_open == 0
            assert (app1.exit_reason or "").startswith("unknown order state")

            restart_start = len(http_trace)
            app2, _ = make_live_app("run2", client)
            _stop_after_ticks(app2, 1)
            await asyncio.wait_for(app2.run(duration_s=None), 5.0)
            return app1, app2, restart_start

    app1, app2, restart_start = asyncio.run(exercise())
    restart_calls = [p for _, p in http_trace[restart_start:]]
    assert "/v1/orders" in restart_calls
    create_idx = restart_calls.index("/v1/orders")
    assert "/v1/orders/open" in restart_calls[:create_idx]
    assert app2.stats["placed"] == 1
    assert app2.switches.get(K9).state == "armed"
    assert app2.shutdown_open == 0
    assert any(e["kind"] == "unknown_state" for e in app1.recent)


# ---- B5: spot propagation ------------------------------------------------------------------

def test_b5_spot_propagation_cancels_resting_bid_within_one_tick_without_book_frame(rigs):
    """B5 Spot-propagation drill: with `spot_cancel_first=True` and `model_weight=0.0`, a ~2
    sigma spot drop with no new Polymarket book frame shifts fair value via `propagate()` and
    cancels the resting bid within one tick."""
    rig = rigs(params=LiveParams(spot_cancel_first=True, model_weight=0.0))
    rig.feed.level = K
    rig.quote()
    oid = _first_bid(rig)["id"]
    p0 = rig.app.decision.fair.p
    assert p0 == pytest.approx(0.745)

    # Spot drops ~2 sigma of the 5 s horizon (~3.1 bp, below the 4-sigma spot-shock trip),
    # with NO new Polymarket book frame.
    sigma_5s = 0.7e-4 * math.sqrt(5.0)
    rig.feed.level = K * (1.0 - 2.0 * sigma_5s)
    rig.advance(0.2)
    rig.tick()

    assert rig.app.decision.shock is False
    assert rig.app.decision.reason is None
    assert rig.app.decision.fair.p < p0 - 0.01
    assert rig.venue.orders == []
    assert rig.app.stats["canceled"] == 1
    assert rig.app.orders[oid].cancel_acked is not None


# ---- B6: GTD required, read deadlines, tick watchdog ---------------------------------------

def test_b6_gtd_failed_under_require_gtd_creates_zero_orders(rigs):
    """B6 GTD check: with `checks=True`, `gtd_ok=False`, and `require_gtd=True`, zero orders are
    created on the venue and `decision.reason == 'dead-man not verified'`."""
    rig = rigs(checks=True, convention="yes", gtd_ok=False)
    assert rig.app.p.require_gtd is True
    rig.frame()
    rig.tick()

    assert rig.venue.created == []
    assert rig.venue.orders == []
    assert rig.app.stats["placed"] == 0
    assert rig.app.gtd_on is False
    assert rig.app.decision.reason == "dead-man not verified"
    rig.assert_held(ticks=3)


def test_b6_midrun_400_goodtill_disables_gtd_and_stops_quoting_without_gtc_fallback(rigs):
    """B6 mid-run GTD failure: a 400 mentioning `goodTillTime` disables `gtd_on` and stops
    quoting under `require_gtd=True` with no GTC fallback."""
    rig = rigs(checks=True, gtd_ok=True)

    def shorts_off(req: dict) -> None:
        if req["intent"] == "ORDER_INTENT_BUY_SHORT":
            raise ApiError(403, '{"message":"short intents not enabled"}', "/v1/orders")

    rig.venue.fail_create = shorts_off
    rig.frame()
    rig.tick()
    rig.frame()
    rig.tick()
    rig.venue.fail_create = None
    assert rig.app.gtd_on is True
    assert rig.venue.orders
    assert all(o["tif"] == "TIME_IN_FORCE_GOOD_TILL_DATE" for o in rig.venue.orders)
    after_checks = len(rig.venue.attempts)

    # Venue begins rejecting goodTillTime; next refresh/re-create disables GTD and halts quoting.
    rig.venue.gtd_ok = False
    rig.advance(rig.app.p.gtd_s - rig.app.p.gtd_refresh_s + 0.1)
    rig.frame()
    rig.tick()  # cancels expiring GTD quote
    rig.advance(0.2)
    rig.frame()
    rig.tick()  # attempts new GTD create -> 400 invalid goodTillTime -> gtd_on = False

    assert rig.app.gtd_on is False
    assert any(e["kind"] == "gtd_disabled" for e in rig.app.recent)
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.app.decision.reason == "dead-man not verified"
    assert rig.venue.orders == []
    assert all(
        req["tif"] != "TIME_IN_FORCE_GOOD_TILL_CANCEL"
        for req in rig.venue.attempts[after_checks:]
    )
    rig.assert_held(ticks=3)


def test_b6_slow_open_orders_hits_reconcile_deadline_cancels_and_trips_tick_watchdog(rigs):
    """B6 deadlines and tick watchdog: a sleeping `open_orders` times out `_reconcile` at
    `reconcile_deadline_s`, cancels resting quotes within one tick, and a tick that outlasts
    every deadline trips the `run()` tick watchdog (`stats['watchdog'] >= 1`). The stall limit
    sits above the reconcile deadline, so a reconcile inside its deadline never trips it."""
    rig = rigs(params=LiveParams(reconcile_deadline_s=0.1, tick_stall_s=0.2))
    rig.quote()
    assert rig.venue.orders

    real_oo = rig.venue.open_orders

    async def slow_oo(slugs=None):
        await asyncio.sleep(0.4)
        return await real_oo(slugs)

    rig.venue.open_orders = slow_oo
    rig.advance(5.1)
    rig.frame()
    rig.tick()

    assert rig.venue.orders == []
    assert rig.app.stats["stage_errors"] >= 1
    assert rig.app.decision.reason == "reconcile failed: quotes held until one completes"

    # A slow reconcile alone ends at its deadline, under tick_stall_s: no watchdog.
    assert rig.app.stats["watchdog"] == 0

    # Work that no deadline covers stalls the tick: the watchdog logs it and cancels all.
    rig.advance(5.1)
    rig.frame()
    real_tick = rig.app.tick

    async def stalled_tick(now):
        await real_tick(now)
        await asyncio.sleep(0.3)

    rig.app.tick = stalled_tick
    _stop_after_ticks(rig.app, 1)
    asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))
    assert rig.app.stats["watchdog"] >= 1
    assert any(e["kind"] == "watchdog" and "tick_ms" in e for e in rig.app.recent)


def test_b6_reconcile_inside_its_deadline_does_not_trip_tick_watchdog(rigs):
    """Dec 7 paper run: a fill-triggered reconcile took ~1.05 s, over the old tick_stall_s of
    1.0, so every fill pulled every quote. A reconcile that ends inside reconcile_deadline_s
    must leave quotes up and the watchdog quiet."""
    rig = rigs(params=LiveParams(reconcile_deadline_s=0.5, tick_stall_s=0.6))
    rig.quote()
    assert rig.venue.orders

    real_oo = rig.venue.open_orders

    async def slow_oo(slugs=None):
        await asyncio.sleep(0.2)
        return await real_oo(slugs)

    rig.venue.open_orders = slow_oo
    rig.advance(5.1)
    rig.frame()
    _stop_after_ticks(rig.app, 1)
    asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))
    assert rig.app.stats["watchdog"] == 0
    assert not any(e["kind"] == "watchdog" for e in rig.app.recent)


def test_params_refuse_tick_stall_at_or_below_reconcile_deadline():
    with pytest.raises(ValueError, match="tick_stall_s must exceed reconcile_deadline_s"):
        LiveParams(reconcile_deadline_s=3.0, tick_stall_s=1.0)


# ---- 3.1: transport error on cancel --------------------------------------------------------

def test_3_1_drill_d_connect_error_on_cancel_and_cancel_all_is_caught_and_recovers(rig):
    """3.1 Drill D (inverted): `httpx.ConnectError` on `cancel` and `cancel_all` does not crash
    `tick()`, marks `cancel_failed`, avoids an immediate cancel storm, and recovers cleanly."""
    rig.quote()
    oid = _first_bid(rig)["id"]
    real_cancel = rig.venue.cancel
    cancel_attempts = {"n": 0}

    async def failing_cancel(order_id: str, slug: str) -> None:
        cancel_attempts["n"] += 1
        raise httpx.ConnectError("network down")

    rig.venue.cancel = failing_cancel
    rig.advance(0.2)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()

    assert cancel_attempts["n"] == 1
    assert oid in rig.app.orders and rig.app.orders[oid].cancel_failed is not None
    assert any(e["kind"] == "cancel_error" for e in rig.app.recent)

    # Inside cancel_retry_s, fast ticks do not storm cancel.
    for _ in range(5):
        rig.advance(0.05)
        rig.frame(bid=0.70, ask=0.71)
        rig.tick()
    assert cancel_attempts["n"] == 1

    # Connectivity returns and cancel_retry_s elapses -> cancels and requotes cleanly.
    rig.venue.cancel = real_cancel
    rig.advance(1.1)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()  # cancel succeeds -> cancel_acked
    rig.advance(0.2)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()  # reconciles cancel and places new quote
    assert rig.venue.orders
    oid2 = _first_bid(rig)["id"]
    assert oid2 != oid

    # Now ConnectError on cancel_all (during spot shock halt) is caught too and recovers.
    real_cancel_all = rig.venue.cancel_all

    async def failing_cancel_all(slugs=None):
        raise httpx.ConnectError("network down")

    rig.venue.cancel_all = failing_cancel_all
    rig.feed.shock_bp = 50.0
    rig.advance(0.2)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()

    assert rig.app.orders[oid2].cancel_failed is not None
    assert any(e["kind"] == "cancel_all_error" for e in rig.app.recent)

    rig.venue.cancel_all = real_cancel_all
    rig.feed.shock_bp = 0.0
    rig.advance(1.1)
    rig.frame(bid=0.70, ask=0.71)
    rig.tick()
    assert rig.venue.orders
    assert rig.switch(K9)["state"] == "armed"


# ---- 3.3: balance reserves resting classification -----------------------------------------

def test_3_3_drill_e_reserving_balance_classifies_reserves_without_tripping_k11(rigs):
    """3.3 Drill E (inverted): when `balances()` holds back resting-bid cost, the first quiet
    reconcile emits `balance_reserves_classified` (`reserves=True`), K11 stays armed, and
    quoting continues."""
    rig = rigs(balance_reserves_resting=True)
    rig.quote()
    assert rig.venue.orders

    rig.advance(60.5)
    rig.frame()
    rig.tick()

    classified = [e for e in rig.app.recent if e["kind"] == "balance_reserves_classified"]
    assert classified and classified[0]["reserves"] is True
    assert rig.app.p.balance_reserves_resting is True
    assert rig.app.cashm.reserve_resting is True
    assert rig.switch(K11)["state"] == "armed"
    assert rig.app.cashm.last.status == "explained"
    assert rig.venue.orders

    # Subsequent balance read remains explained and keeps quoting.
    rig.advance(60.5)
    rig.frame()
    rig.tick()
    assert rig.switch(K11)["state"] == "armed"
    assert rig.venue.orders


# ---- 3.4 & 3.5: shutdown reconcile and cancel_all([]) retry --------------------------------

def test_3_4_shutdown_reconciles_final_fill_into_app_fills_and_q(rig):
    """3.4 Shutdown reconcile: a fill that lands right before `stop_request = True` is reconciled
    and booked into `app.fills` and `app.q` during `_shutdown`."""
    rig.quote()
    slug = rig.slug()
    oid = _first_bid(rig)["id"]

    def fill_and_stop(_n: int) -> None:
        rig.venue.fill(oid)

    _stop_after_ticks(rig.app, 1, on_tick=fill_and_stop)
    asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))

    assert rig.app.stats["fills"] == 1
    assert len(rig.app.fills) == 1
    assert rig.app.q[slug] == 1.0
    assert rig.switch(K9)["state"] == "armed"
    assert rig.app.shutdown_open == 0


def test_3_5_shutdown_calls_cancel_all_empty_when_order_remains_open(rig):
    """3.5 Shutdown retry: if an open order remains on the venue after the market cancel_all,
    `_shutdown` calls `cancel_all([])` across all markets."""
    rig.quote()
    other_slug = slug_for(ASSET, HORIZON, BASE - STEP)

    def leave_stray_order(_n: int) -> None:
        rig.venue.orders.append({
            "id": "leftover",
            "marketSlug": other_slug,
            "intent": "ORDER_INTENT_BUY_LONG",
            "price": {"value": "0.30", "currency": "USD"},
            "quantity": 1.0,
            "leavesQuantity": 1.0,
            "postOnly": True,
            "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
            "gtt": None,
        })
        rig.venue.docs["leftover"] = {
            "id": "leftover",
            "state": "ORDER_STATE_NEW",
            "cumQuantity": "0",
        }

    _stop_after_ticks(rig.app, 1, on_tick=leave_stray_order)
    asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))

    assert [] in rig.venue.cancel_all_calls
    assert rig.venue.orders == []
    assert rig.app.shutdown_open == 0
    assert any(
        e["kind"] == "cancel_all" and e.get("slug") == "*" and e.get("why") == "shutdown retry"
        for e in rig.app.recent
    )


# ---- 3.6: background task death ------------------------------------------------------------

def test_3_6_feed_task_death_logs_task_died_and_exits_run_cleanly(rig):
    """3.6 Background task death (required task): `feed.run()` raising logs `task_died` and
    exits `run()` cleanly while cancelling open orders."""
    rig.quote()

    async def dead_feed() -> None:
        await asyncio.sleep(0)
        raise RuntimeError("feed exploded")

    rig.feed.run = dead_feed
    out = asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))

    assert isinstance(out, dict)
    assert rig.venue.orders == []
    assert rig.app.exit_reason == "task died (feed): RuntimeError"
    died = [e for e in rig.app.recent if e["kind"] == "task_died"]
    assert len(died) == 1
    assert died[0]["task"] == "feed" and died[0]["stop"] is True
    assert "feed exploded" in died[0]["error"]


def test_3_6_private_task_death_logs_task_died_while_run_continues(rig):
    """3.6 Background task death (optional private task): `private.run()` raising logs
    `task_died` with `stop=False` while `run()` keeps running normally."""
    class DeadPrivate:
        live = False
        frames = 0
        connects = 0
        disconnects = 0
        last_error = None

        async def run(self) -> None:
            await asyncio.sleep(0)
            raise RuntimeError("private socket exploded")

    rig.app.private = DeadPrivate()
    rig.frame()
    _stop_after_ticks(rig.app, 5)
    out = asyncio.run(asyncio.wait_for(rig.app.run(duration_s=None), 5.0))

    assert out["loops"] >= 4
    assert rig.app.exit_reason == "stop requested (dashboard)"
    died = [e for e in rig.app.recent if e["kind"] == "task_died"]
    assert len(died) == 1
    assert died[0]["task"] == "private" and died[0]["stop"] is False
    assert "private socket exploded" in died[0]["error"]
