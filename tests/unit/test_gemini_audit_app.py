"""Gemini audit fixes in the live app's money path (#1, #2, #8, #10, #15, #16, #23)."""
import asyncio
import contextlib
from dataclasses import replace

import pytest

from strategy.live.app import K3, K11, K14_WINDOW, Order, _Recon
from strategy.live.cash import CashCheck, CashModel
from tests.unit.test_live_app import SLUG, T0, _decide_env, _long_one, frame, market, run
from venues.pm_us.client import ApiError


def _takers(venue, n):
    return [r for r in venue.created[n:] if r["participateDontInitiate"] is False]


def _arm(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, flatten_at_s=90.0)
    app.risk.p = app.p
    clock[0] = app.window.end - 89.0
    return clock, venue, books, app


def _tick(app, books, clock, dt):
    clock[0] += dt
    frame(books, clock)
    run(app, clock)


# ---- #1: automatic flatten retries ----------------------------------------------------------
def test_flatten_retries_after_the_first_send_raised(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    real = venue.create
    fails = {"on": True}

    async def flaky(req):
        if req["participateDontInitiate"] is False and fails["on"]:
            raise ApiError(400, '{"message":"bad"}', "/v1/orders")
        return await real(req)
    venue.create = flaky
    runs = []
    real_flatten = app._flatten

    async def counting(w, why, **kw):
        runs.append(clock[0])
        return await real_flatten(w, why, **kw)
    app._flatten = counting
    n = len(venue.created)
    _tick(app, books, clock, 0.0)
    assert len(runs) == 1 and not _takers(venue, n)      # every send raised
    fails["on"] = False
    _tick(app, books, clock, 0.3)                        # inside the 1 s spacing: nothing
    assert len(runs) == 1
    _tick(app, books, clock, 1.0)                        # >= 1 s after the first try
    assert len(runs) == 2 and runs[1] - runs[0] >= 1.0
    assert len(_takers(venue, n)) == 1 and venue.pos == 0.0
    assert app._flatten_retries[app.window.slug] == 1


def test_flatten_retries_after_a_cancelled_remainder(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    venue.bid = 0.70                      # the venue's touch is lower: the exit at 0.74 rests
    n = len(venue.created)
    _tick(app, books, clock, 0.0)
    assert len(_takers(venue, n)) == 1 and venue.pos == 1.0
    assert any(o["intent"] == "ORDER_INTENT_SELL_LONG" for o in venue.orders)
    venue.bid = 0.74                      # then the market comes back to it
    for _ in range(12):                   # the exit lapses after exit_cancel_after_s, retry later
        _tick(app, books, clock, 0.5)
        if len(_takers(venue, n)) >= 2:
            break
    assert len(_takers(venue, n)) == 2 and venue.pos == 0.0


def test_flatten_retries_are_bounded(tmp_path, monkeypatch):
    from strategy.live.app import FLATTEN_AUTO_RETRIES
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    real = venue.create

    async def refuse(req):
        if req["participateDontInitiate"] is False:
            raise ApiError(400, '{"message":"bad"}', "/v1/orders")
        return await real(req)
    venue.create = refuse
    runs = []
    real_flatten = app._flatten

    async def counting(w, why, **kw):
        runs.append(clock[0])
        return await real_flatten(w, why, **kw)
    app._flatten = counting
    for _ in range(12):
        _tick(app, books, clock, 1.1)
        clock[0] = min(clock[0], app.window.end - 10.0)   # stay inside the window
    assert app._flatten_retries[app.window.slug] == FLATTEN_AUTO_RETRIES
    assert len(runs) == FLATTEN_AUTO_RETRIES + 1


def test_no_flatten_retry_while_a_create_outcome_is_unknown(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    app._wd_flattened.add(app.window.slug)
    app._unknown_state = {"why": "test"}
    app._retry_refused_flatten(app.window, clock[0] + 5.0)
    assert app.window.slug in app._wd_flattened
    app._unknown_state = None
    app._retry_refused_flatten(app.window, clock[0] + 5.0)
    assert app.window.slug not in app._wd_flattened


def test_no_flatten_retry_while_an_exit_rests_or_the_window_closes(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    slug = app.window.slug
    app._wd_flattened.add(slug)
    app._retry_refused_flatten(app.window, app.window.end - 0.5)    # past the "window closing" cut
    assert slug in app._wd_flattened
    app.orders["e1"] = Order("e1", slug, "ask", 0.74, 1.0, 1.0, clock[0], 0.74, exit=True)
    app._retry_refused_flatten(app.window, clock[0] + 5.0)
    assert slug in app._wd_flattened


# ---- #2: K3 and K14_WINDOW do not stop an automatic flatten ----------------------------------
def test_flatten_fires_under_k3_and_k14_window(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    app.feed.last_resid_bp = lambda n: [9.0, 9.0, 9.0]     # K3 trips on this tick
    app.switches.latch(K14_WINDOW, clock[0], "test")
    n = len(venue.created)
    _tick(app, books, clock, 0.0)
    assert app.switches.active(K3) and app.switches.active(K14_WINDOW)
    assert len(_takers(venue, n)) == 1


def test_flatten_still_waits_for_other_halts(tmp_path, monkeypatch):
    clock, venue, books, app = _arm(tmp_path, monkeypatch)
    app.feed.last_resid_bp = lambda n: [9.0, 9.0, 9.0]
    app.switches.latch(K11, clock[0], "test")                # K11 with K3: still blocked
    n = len(venue.created)
    _tick(app, books, clock, 0.0)
    assert not _takers(venue, n)


# ---- #8: one cash check per balance read; K11 release; unposted debits -----------------------
def test_cash_model_checks_once_per_balance_read(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    calls = []
    real = app.cashm.check

    def counting(*a, **k):
        calls.append(1)
        return real(*a, **k)
    app.cashm.check = counting
    app._last_balance = float("-inf")
    bal0 = venue.balances_calls
    asyncio.run(app._reconcile(app.window, clock[0], force_positions=True))
    assert venue.balances_calls > bal0
    assert len(calls) == venue.balances_calls - bal0


def test_k11_auto_release_refuses_when_the_residual_would_pass_its_limit(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, k11_auto_release_usd=0.10, balance_lag_s=1.0)
    app.switches.latch(K11, clock[0], "test")
    app.cashm.base = 35.0
    app.cashm.residual = app.cashm.residual_usd - 0.02      # 0.02 below the limit
    c = CashCheck("unexplained", 0.08, 35.0, 0.05)
    now = clock[0]
    app._k11_auto_release(now, c)
    app._k11_auto_release(now + 1.5, c)
    assert app.switches.active(K11)                          # 0.08 more would pass the limit
    assert app.cashm.residual_over
    app.switches.release(K11, now)
    app.switches.latch(K11, now, "test")
    app.cashm.residual, app.cashm.residual_over = 0.0, False
    app._k11_clear_since = None
    app._k11_auto_release(now + 10.0, c)
    app._k11_auto_release(now + 12.0, c)
    assert not app.switches.active(K11)                      # inside the limit: released


def test_unposted_debits_reserved_when_unexplained():
    m = CashModel(0.05, 60.0, False)
    m.check(0.0, 35.0, 0.0)
    m.flow(1.0, -3.0)
    m.last = CashCheck("unexplained", 1.0, 32.0, 0.05)
    assert m.unposted_debits(2.0) == pytest.approx(3.0)
    m.last = CashCheck("explained", 0.0, 32.0, 0.05)
    assert m.unposted_debits(2.0) == 0.0


# ---- #10: flatten re-reads the book per piece; carried orders carry the venue price -----------
def test_flatten_stops_when_the_book_goes_stale_between_pieces(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    venue.pos = app.q[SLUG] = 3.0
    app.g.caps = replace(app.g.caps, max_order_contracts=1.0)
    venue.bid = 0.70                                       # exits rest, so more pieces are due
    real = books.staleness
    n = len(venue.created)

    def staleness(*a, **k):
        return real(*a, **k) if not _takers(venue, n) else "stale in the test"
    books.staleness = staleness
    res = asyncio.run(app._flatten(app.window, "test"))
    assert len(_takers(venue, n)) == 1                     # one piece, then the book was refused
    assert "book not usable" in res.get("partial", "")


def test_carried_orders_go_to_the_guard_with_the_venue_price(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.orders.clear()
    app.conv = "no"
    app.orders["s1"] = Order("s1", SLUG, "ask", 0.30, 1.0, 1.0, clock[0], 0.3,
                             intent="ORDER_INTENT_BUY_SHORT")
    seen = {}
    app.g.sync = lambda cash, oo, q, unposted=0.0: seen.update(oo=oo)
    app._recon_settle(app.window, clock[0], _Recon(q_old=0.0))
    assert float(seen["oo"][0]["price"]["value"]) == pytest.approx(0.70)   # 1 - 0.30


# ---- #15: carried windows ----------------------------------------------------------------------
def test_a_carried_window_stays_out_of_the_summary_and_the_breakers(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app._carried_start = {SLUG}
    seen = []
    app.risk.on_window = lambda now, pnl: seen.append(pnl)
    clock[0] = T0 + 330
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    assert app.results[-1]["carried"] is True
    assert app._windows_out == [] and seen == []


def test_an_ordinary_window_still_counts(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    seen = []
    app.risk.on_window = lambda now, pnl: seen.append(pnl)
    clock[0] = T0 + 330
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    assert "carried" not in app.results[-1]
    assert len(app._windows_out) == 1 and len(seen) == 1


# ---- #16: the roll reconcile backs off ---------------------------------------------------------
def test_a_failing_roll_reconcile_waits_between_attempts(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    calls = []

    async def broken(*a, **k):
        calls.append(clock[0])
        raise RuntimeError("read failed")
    app._reconcile = broken
    clock[0] = app.window.end + 0.1
    for _ in range(10):                                    # 50 ms ticks
        clock[0] += 0.05
        with contextlib.suppress(RuntimeError):
            asyncio.run(app._windows(clock[0]))
    assert len(calls) == 1
    clock[0] += 1.1
    with contextlib.suppress(RuntimeError):
        asyncio.run(app._windows(clock[0]))
    assert len(calls) == 2


# ---- #23: _place uses the unbooked position; reducing orders below the minimum are dropped -----
def test_place_reads_the_position_with_unbooked_fills(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0)
    venue = app.c
    app.q.pop(SLUG, None)
    app._q_unbooked[SLUG] = 1.0                            # a fill booked, the position not yet
    app.g.sync(35.0, [], app.q)
    from strategy.live.quoter import Want
    asyncio.run(app._place(app.window, Want("ask", 0.90, 1.0), 0.5, exit=True))
    assert venue.created and venue.created[-1]["intent"] == "ORDER_INTENT_SELL_LONG"


def test_reducing_quote_below_the_minimum_trade_quantity_is_not_sent(tmp_path, monkeypatch):
    clock, books, app = _decide_env(tmp_path, monkeypatch, model_weight=0.0,
                                    delta_latency_frac=1e6, min_abs_moneyness=0.0,
                                    max_abs_moneyness=0.5, band_hysteresis=0.0,
                                    reduce_outside_band=False, flatten_at_s=0.0)
    frame(books, clock, bid=0.40, ask=0.45)
    w = replace(app.window, min_qty=1.0)
    app.window = w
    app.wind_down = True
    app.q[SLUG] = 0.30                                     # less than one contract
    d = app._decide(w, clock[0])
    assert d.wants == [] and "minimum trade quantity" in (d.reason or "")
    app.q[SLUG] = 2.0
    d = app._decide(w, clock[0])
    assert d.wants and all(x.qty >= 1.0 for x in d.wants)


def test_resume_pressed_during_a_timed_flatten_is_not_overwritten(tmp_path, monkeypatch):
    """Gemini audit #17: PAUSE before the T-90 flatten, RESUME while it is awaited: the app
    must not restore the old pause afterwards."""
    from tests.unit.test_live_app import _long_one, frame, run
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.p = replace(app.p, flatten_at_s=90.0)
    app.manual_pause = True
    clock[0] = app.window.end - 89.0

    async def fake_flatten(w, why, **kw):
        app._flatten_started_t = clock[0]
        app.manual_pause = True
        app.manual_pause = False                      # what the dashboard's RESUME does
        app._operator_resume_t = clock[0] + 0.1
        return {"result": "sent"}

    app._flatten = fake_flatten
    frame(books, clock)
    run(app, clock)
    assert app.window.slug in app._wd_flattened
    assert app.manual_pause is False


# ---- council review of the Gemini fix (Dec 10) -------------------------------------------------
def test_automatic_flatten_refuses_under_a_cash_halt_but_the_operator_flatten_does_not(
        tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app.switches.update(K11, clock[0], True, "test")
    n = len(venue.created)
    res = asyncio.run(app._flatten(app.window, "auto", auto=True))
    assert res.get("refused", "").startswith("halt: k11") and not _takers(venue, n)
    res = asyncio.run(app._flatten(app.window, "operator"))
    assert len(_takers(venue, n)) == 1


def test_flatten_stops_when_k9_latches_between_pieces(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    venue.pos = app.q[SLUG] = 3.0
    app.g.caps = replace(app.g.caps, max_order_contracts=1.0)
    venue.bid = 0.70                                       # exits rest, so more pieces are due
    real = app._reconcile
    n = len(venue.created)

    async def recon(*a, **k):
        await real(*a, **k)
        if _takers(venue, n):
            app.recon_mismatch = "test"
    app._reconcile = recon
    res = asyncio.run(app._flatten(app.window, "test"))
    assert len(_takers(venue, n)) == 1
    assert "K9" in res.get("partial", "")


def test_a_reducing_ask_on_a_flat_position_is_not_sent(tmp_path, monkeypatch):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch, conv="yes")   # shorts allowed
    from strategy.live.quoter import Want
    monkeypatch.setattr(app, "_q_now", lambda slug: 0.0)  # a fill booked since the decision
    n = len(venue.created)
    asyncio.run(app._place(app.window, Want("ask", 0.80, 1.0), 0.75, reduce_only=True))
    asyncio.run(app._place(app.window, Want("ask", 0.74, 1.0), 0.75, exit=True))
    assert len(venue.created) == n


def test_a_reducing_order_is_sized_to_the_position_at_send_time(tmp_path, monkeypatch, conv="yes"):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch, conv="yes")
    from strategy.live.quoter import Want
    app.orders.clear()
    n = len(venue.created)
    asyncio.run(app._place(app.window, Want("ask", 0.74, 3.0), 0.75, exit=True))
    assert [r["quantity"] for r in venue.created[n:]] == [1.0]


@pytest.mark.parametrize("presses, paused", [(("pause", "resume"), False),
                                             (("resume", "pause"), True), ((), False)])
def test_the_operator_s_latest_press_during_a_flatten_wins(tmp_path, monkeypatch, presses,
                                                          paused):
    clock, venue, books, app = _long_one(tmp_path, monkeypatch)
    app._flatten_started_t = clock[0]
    for i, p in enumerate(presses):
        setattr(app, f"_operator_{p}_t", clock[0] + 0.1 * (i + 1))
    app.manual_pause = True
    app._restore_pause_after_flatten(SLUG, False)
    assert app.manual_pause is paused
