"""Codex audit (2026-12-09) reconciliation findings in the live app: #16 (a terminal private frame
during an awaited reconcile read), #15 (a stale open-order listing read as a bust), #3 and #4
(guard reservations and unposted debits). The fakes and helpers are test_live_app's."""
import asyncio
import json

import pytest

from strategy.live.app import Order
from strategy.live.cash import position_flow
from tests.unit.test_live_app import SLUG, T0, frame, run
from tests.unit.test_live_round8 import (  # noqa: F401 (env: clock, venue, books, app)
    K9,
    env,
    hide,
    read_now,
)

K10 = "k10_fill_busted"
K11 = "k11_balance"


def _private(app, t, body):
    app.on_private_frame(t, json.dumps(body))


# ---- #16: a terminal frame inside a reconcile read books its fill once ---------------------
@pytest.mark.parametrize("read", ["open_orders", "positions"])
def test_terminal_frame_during_a_reconcile_read_books_the_fill_once(env, read):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)                                    # the venue fills it ...
    asyncio.run(app._cancel(oid, "requote"))           # ... and the cancel is acknowledged
    clock[0] += 1.1                                    # past the forced-reconcile gap
    frame(books, clock)
    real = getattr(venue, read)

    async def read_with_terminal_frame(*args):
        # the terminal private frame lands while this read is in flight
        _private(app, clock[0], {"order": {"id": oid, "state": "ORDER_STATE_FILLED",
                                           "cumQuantity": "1"}})
        return await real(*args)

    setattr(venue, read, read_with_terminal_frame)
    if read == "positions":
        # the first listing still shows the order open (it lags the fill), so the frame lands
        # after the order was seen open and the fill is not yet in the books
        real_open, stale = venue.open_orders, [True]

        async def lagging_listing(slugs):
            rows = await real_open(slugs)
            if stale:
                stale.pop()
                rows.append({"id": oid, "marketSlug": SLUG, "intent": "ORDER_INTENT_BUY_LONG",
                             "price": {"value": "0.66"}, "quantity": 1.0,
                             "leavesQuantity": 1.0})
            return rows

        venue.open_orders = lagging_listing
    read_now(app, clock)
    assert app.stats["fills"] == 1                     # one fill, not a fill and a ghost
    assert app.stats["mismatches"] == 0 and not app.switches.active(K9)
    assert app.q[SLUG] == 1.0 and oid not in app.orders


# ---- #15: a stale open-order listing is not bust evidence ----------------------------------
def _partial(venue, oid, qty):
    """The venue fills `qty` of a resting bid; the order stays open."""
    o = next(x for x in venue.orders if x["id"] == oid)
    o["leavesQuantity"] = float(o["leavesQuantity"]) - qty
    venue.pos += qty
    venue.cash += position_flow(venue.pos - qty, "bid", float(o["price"]["value"]), qty)
    cum = float(o["quantity"]) - o["leavesQuantity"]
    venue.docs[oid].update(state="ORDER_STATE_PARTIALLY_FILLED", cumQuantity=f"{cum:g}")


def _reconcile(app, clock):
    """One reconciliation, with no quoting: the partial fill is not reacted to by a new decision."""
    asyncio.run(app._reconcile(app.window, clock[0]))


def test_a_stale_listing_showing_more_open_is_not_a_bust(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    stale = [dict(o) for o in venue.orders]      # the listing before the fill
    _partial(venue, oid, 0.5)
    _reconcile(app, clock)
    assert app.stats["fills"] == 1 and app.q[SLUG] == 0.5
    real_open = venue.open_orders

    async def lagging_listing(slugs):            # an older snapshot is served again
        await real_open(slugs)
        return [dict(o) for o in stale]

    venue.open_orders = lagging_listing
    _reconcile(app, clock)
    assert app.stats["busts"] == 0 and not app.switches.active(K10)
    assert app.q[SLUG] == 0.5 and app.orders[oid].leaves == 0.5
    venue.open_orders = real_open
    _reconcile(app, clock)
    assert app.stats["busts"] == 0 and app.stats["fills"] == 1


# ---- #15: a bust over several partial fills reverses every one of them ---------------------
def test_a_bust_spanning_two_partial_fills_reverses_both(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    now = clock[0]
    o = Order("P1", SLUG, "bid", 0.40, 1.0, 1.0, now, 0.40, intent="ORDER_INTENT_BUY_LONG")
    c0 = app.cashm.expected(0.0)
    app._on_fill(o, 0.5, now)
    o.leaves = 0.5
    app._on_fill(o, 0.5, now)
    o.leaves = 0.0
    assert app.cashm.expected(0.0) == pytest.approx(c0 - 0.40)
    app._on_bust(o, 1.0, now)                    # the venue takes back both halves
    o.leaves = 1.0
    assert app.cashm.expected(0.0) == pytest.approx(c0)
    assert app.q.get(SLUG, 0.0) + app._q_unbooked.get(SLUG, 0.0) == pytest.approx(0.0)


# ---- #3: a tracked order the listing omits keeps its reservation ---------------------------
def test_a_tracked_order_missing_from_the_listing_still_reserves_its_cost(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    cost = 0.66                                  # one bid at 0.66, worst case
    hide(venue, oid, clock, until=clock[0] + 1000.0)   # listing and lookup both lag
    clock[0] += 0.2
    _reconcile(app, clock)
    assert oid in app.orders and app.orders[oid].absent
    assert app.g.loss_used() == pytest.approx(cost)     # not released by the lagging list


# ---- #4: a debit the balance has not posted yet is reserved --------------------------------
def test_a_fill_whose_cash_has_not_posted_is_still_counted_by_the_guard(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.lag_cash = True                        # the balance posts the fill later
    venue.fill(oid)                              # filled: off the listing, cash not yet posted
    clock[0] += 0.2
    _reconcile(app, clock)
    assert app.stats["fills"] == 1 and app.cashm.last.status == "pending"
    assert app.g.loss_used() == pytest.approx(0.66)     # the spend, before it posts
    venue.post_cash()
    clock[0] += 0.2
    _reconcile(app, clock)
    assert app.cashm.last.status == "explained"
    assert app.g.loss_used() == pytest.approx(0.66)     # and after: it is in the cash now


# ---- #13: execution economics on early (pre-ACK) and late (after drop) private frames ------
def _execution(oid, eid, qty, px, fee=None):
    e = {"type": "EXECUTION_TYPE_FILL", "id": eid, "order": {"id": oid},
         "lastShares": f"{qty}", "lastPx": {"value": f"{px}"}, "aggressor": True}
    if fee is not None:
        e["commissionNotionalCollected"] = {"value": f"{fee}"}
    return {"execution": e}


def test_a_priced_execution_before_the_ack_is_booked_once(env, monkeypatch):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    real_create = venue.create

    async def create_with_early_execution(req):
        r = await real_create(req)               # the venue fills it at 0.64, not the 0.66 limit
        oid = r["id"]
        venue.fill(oid)
        app.on_private_frame(clock[0], json.dumps(
            {"order": {"id": oid, "state": "ORDER_STATE_FILLED", "cumQuantity": "1"},
             **_execution(oid, "e1", 1.0, 0.64)}))
        return r

    monkeypatch.setattr(venue, "create", create_with_early_execution)
    run(app, clock)                              # the create's frame lands before the ACK
    assert "e1" in app._exec_seen
    assert app._venue_q.get("o1") == 1.0
    assert any(abs(a - 0.02) < 1e-9 for _, a in app.cashm.flows)   # the 0.02 improvement


def test_a_priced_execution_after_the_drop_adjusts_cash_once(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    asyncio.run(app._cancel(oid, "requote"))
    clock[0] += 0.2
    _reconcile(app, clock)                       # the order is terminal and dropped
    assert oid not in app.orders and oid in app._dropped
    n_flows = len(app.cashm.flows)
    app.on_private_frame(clock[0], json.dumps(_execution(oid, "e9", 1.0, 0.64)))
    app.on_private_frame(clock[0], json.dumps(_execution(oid, "e9", 1.0, 0.64)))  # a replay
    improvements = [a for _, a in list(app.cashm.flows)[n_flows:] if abs(a - 0.02) < 1e-9]
    assert len(improvements) == 1 and "e9" in app._exec_seen


# ---- #14: a commission for part of a fill does not replace the whole provisional fee -------
def test_a_commission_for_one_of_two_contracts_keeps_the_estimate_for_the_rest(env):  # noqa: F811
    from strategy.live.app import Order as _Order
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    now = clock[0]
    o = _Order("X2", SLUG, "ask", 0.50, 2.0, 2.0, now, 0.50, exit=True,
               intent="ORDER_INTENT_SELL_LONG")
    app.orders["X2"] = o
    app._on_fill(o, 1.0, now)                    # the first contract fills; provisional fee
    o.leaves = 1.0
    app.on_private_frame(now, json.dumps(_execution("X2", "x2a", 1.0, 0.50, fee=0.01)))
    app._on_fill(o, 1.0, now)                    # the second contract; its commission is not in
    o.leaves = 0.0
    booked = float(app._exit_fee_booked["X2"])   # venue fee for contract one, estimate for two
    assert booked == pytest.approx(0.01 + float(app._exit_fee_delta(o, 1.0, 2.0)), abs=1e-9)


# ---- #12: an unexplained cash change is not absorbed by the auto-release or by re-anchoring -----
def test_an_enduring_unexplained_withdrawal_keeps_k11_latched_past_the_hold(env):  # noqa: F811
    """W2-11 (user decision) still absorbs one sustained gap within 10c; audit #12 adds that the
    absorbed gaps sum, and past `k11_residual_usd` (25c) K11 stays latched for review."""
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)

    def hold_gap():
        venue.cash -= 0.08                       # an 8 cent withdrawal nothing explains
        clock[0] += 61.0                         # past the 60 s balance cadence
        read_now(app, clock)
        assert app.switches.active(K11)
        for _ in range(4):                       # 244 s, past the 180 s hold, reads within 63 s
            clock[0] += 61.0
            frame(books, clock)
            read_now(app, clock)

    hold_gap()
    assert not app.switches.active(K11)          # absorbed and released, as W2-11 decided
    assert abs(app.cashm.residual + 0.08) < 1e-9
    hold_gap()
    hold_gap()
    hold_gap()                                   # 32c absorbed in total: past the 25c limit
    assert app.switches.active(K11)              # held for review, not absorbed and released


def test_repeated_small_unexplained_debits_accumulate_to_a_halt(env):  # noqa: F811
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    for i in range(18):                          # 1.5 cent debits, each inside the 2 cent tol
        venue.cash -= 0.015
        clock[0] += 61.0
        frame(books, clock)
        read_now(app, clock)
        if i == 0:
            assert not app.switches.active(K11)  # one routine cent-level gap is not a halt
    assert app.switches.active(K11)              # 27c in total, past the 25c limit


# ---- #19: a carried position sold in this run is not session profit -----------------------
def test_a_carried_position_sold_this_run_books_no_session_profit(env):  # noqa: F811
    from tests.unit.test_live_app import market
    from tests.unit.test_live_session_stop import _set_limit
    clock, venue, books, app = env
    _set_limit(app, 3.0)
    app.q[SLUG] = 3.0                            # the three contracts a previous run left
    venue.pos = 3.0
    frame(books, clock)
    run(app, clock)                              # the first reconcile sees them
    assert app.q[SLUG] == 3.0 and not app.switches.active(K9)
    for _ in range(3):                           # the exit manager sells them at the touch
        clock[0] += app.p.reconcile_orders_s + 0.1
        frame(books, clock)
        run(app, clock)
    assert app.window_fills.get(SLUG) and app.q.get(SLUG, 0.0) == 0.0
    clock[0] = T0 + 330
    venue.market_doc = market(resolved_up=False)  # settles Down: the sale is all the window pays
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    assert app.results[-1]["pnl"] > 2.0          # the raw window figure counts the sale
    assert app.session_pnl == pytest.approx(0.0, abs=1e-9)   # not counted toward the stop


# ---- #31: flatten-on-stop waits a bounded time for its exit before the cancel-all -----------
def test_flatten_on_stop_waits_for_its_exit_before_the_cancel_all(env):  # noqa: F811
    from tests.unit.test_live_round8 import _long_one
    clock, venue, books, app = env
    venue.bid = 0.60                             # the exit rests at the touch instead of crossing
    _long_one(clock, venue, books, app)
    app.flatten_on_stop, app.exit_reason = True, "stop requested (dashboard)"
    filled = []

    async def sleep(dt):                         # the exit fills while the shutdown waits
        clock[0] += dt
        if not filled:
            exit_oid = next(o["id"] for o in venue.orders
                            if o["intent"] == "ORDER_INTENT_SELL_LONG")
            venue.fill(exit_oid)
            filled.append(exit_oid)

    app._sleep = sleep
    asyncio.run(app._shutdown_steps([], None))
    assert filled, "the shutdown must wait for the exit, not cancel it at once"
    assert venue.pos == 0.0                      # the exit filled before the cancel-all
    res = app.flatten_result
    assert res["result"] == "sent" and res["remainder"] == 0.0


# ---- #17 (rest): a position above the order size cap is closed in allowed pieces -----------
def test_a_flatten_above_the_order_size_cap_closes_in_allowed_pieces(env):  # noqa: F811
    clock, venue, books, app = env
    app.q[SLUG] = 7.0                            # carried; above the 5-contract order cap
    venue.pos = 7.0
    frame(books, clock)
    run(app, clock)
    assert app.q[SLUG] == 7.0 and not app.switches.active(K9)
    res = asyncio.run(app._flatten(app.window, "test"))
    assert res["ok"] is True, res
    assert all(r["quantity"] <= 5.0 for r in venue.created)      # no over-cap order went out
    assert venue.pos == 0.0 and app.q.get(SLUG, 0.0) == 0.0


# ---- #33: incomplete market rules are refused; sub-cent ticks reach the wire ----------------
def _up_down_market(**over):
    m = {"slug": "cpc-btc-updown-5m-2026-11-29-1013z", "status": "MARKET_STATUS_OPEN",
         "orderPriceMinTickSize": 0.01, "minimumTradeQty": 0.01, "feeCoefficient": 0.11,
         "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                             "asset": {"symbol": "btc"}, "horizon": "5m",
                             "windowStart": "2026-11-29T17:08:00Z",
                             "windowEnd": "2026-11-29T17:13:00Z"}}
    m.update(over)
    return m


@pytest.mark.parametrize("field", ["orderPriceMinTickSize", "minimumTradeQty", "feeCoefficient"])
def test_a_window_missing_a_trading_rule_is_refused_not_defaulted(field):
    from venues.pm_us.markets import parse_window
    m = _up_down_market()
    del m[field]
    assert parse_window(m) is not None and not parse_window(m).rules_ok
    assert parse_window(_up_down_market()).rules_ok


def test_a_sub_cent_tick_reaches_the_wire_with_its_precision():
    from venues.pm_us.orders import Quote, order_request
    req = order_request(Quote("cpc-btc-updown-5m-2026-11-29-1013z", "bid", 0.723, 1.0),
                        0.0, "yes", tick=0.001)
    assert req["price"]["value"] == "0.723"
    assert order_request(Quote("cpc-btc-updown-5m-2026-11-29-1013z", "bid", 0.72, 1.0),
                         0.0, "yes")["price"]["value"] == "0.72"


def test_a_market_without_its_tick_is_not_quoted(env):  # noqa: F811
    from tests.unit.test_live_app import market
    clock, venue, books, app = env
    doc = market()
    del doc["orderPriceMinTickSize"]
    venue.market_doc = doc
    frame(books, clock)
    run(app, clock)
    assert venue.created == [] and app.orders == {}
