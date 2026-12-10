"""Round 8 fixes to the live app (docs/results/gemini_audit_round8_20261208.md): W5-1 to W5-4,
W4-3 to W4-5, W7-1, W7-4, W7-6, W2-2 and W3-9. The fakes and helpers are test_live_app's."""
import asyncio
import json
import math
import time

import pytest

from strategy.live.app import YOUNG_ORDER_S, Order
from strategy.live.params import LiveParams
from strategy.live.quoter import no_quote_reason
from tests.unit.test_live_app import SLUG, T0, K, frame, make_app, market, run
from venues.pm_us.client import ApiError

SLUG2 = "cpc-btc-updown-5m-2026-11-29-1018z"   # the window after SLUG (T0 + 300 s)
K9 = "k9_reconciliation"


@pytest.fixture
def env(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    return clock, venue, books, app


@pytest.fixture
def checked_env(tmp_path, monkeypatch):
    """Venue checks run against a venue whose convention is yes: both sides quote."""
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, checks=True, convention="yes")
    return clock, venue, books, app


def read_now(app, clock):
    """One loop that reads the venue now (a forced reconcile)."""
    app._force_reconcile = True
    run(app, clock)


def hide(venue, oid, clock, until):
    """Both views of the venue leave `oid` out until `until`: the listing omits it and the
    lookup 404s (the listing lag after a create, Dec 8 run 51490)."""
    real_open, real_order = venue.open_orders, venue.order

    async def open_orders(slugs):
        rows = await real_open(slugs)
        return [r for r in rows if not (r["id"] == oid and clock[0] < until)]

    async def order(oid_):
        if oid_ == oid and clock[0] < until:
            raise ApiError(404, '{"message":"not found"}', f"/v1/order/{oid_}")
        return await real_order(oid_)

    venue.open_orders, venue.order = open_orders, order


def roll(clock, venue, books):
    """The clock passes SLUG's end and the venue lists SLUG2."""
    clock[0] = T0 + 350.0
    venue.market_doc = market(slug=SLUG2, start=T0 + 300, end=T0 + 600)
    frame(books, clock, slug=SLUG2)


def private(app, oid, state, cum, t=None):
    app.on_private_frame(time.time() if t is None else t, json.dumps(
        {"order": {"id": oid, "state": state, "cumQuantity": cum}}))


# ---- W5-1: a new order is never booked from its absence ------------------------------------
def test_w51_new_order_hidden_for_a_second_is_kept_and_not_booked(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    hide(venue, oid, clock, until=clock[0] + 1.0)
    clock[0] += 0.2
    frame(books, clock)
    read_now(app, clock)
    assert oid in app.orders and app.orders[oid].absent
    assert app.stats["fills"] == 0 and app.stats["mismatches"] == 0
    assert len(venue.created) == 1                    # kept, not placed again
    clock[0] += 1.0                                   # the venue shows it resting again
    frame(books, clock)
    read_now(app, clock)
    assert oid in app.orders and not app.orders[oid].absent
    assert app.stats["fills"] == 0 and app.stats["mismatches"] == 0
    assert len(venue.created) == 1


def test_w51_new_order_hidden_then_filled_books_its_fill_once(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    until = clock[0] + 1.0
    hide(venue, oid, clock, until)
    venue.fill(oid)                                   # filled while both views hide it
    # the venue's positions already show the fill: inside the young period the gap waits for
    # the order's lookup, so there is no ghost fill and no freeze
    clock[0] += 0.2
    frame(books, clock)
    read_now(app, clock)
    assert app.stats["fills"] == 0 and oid in app.orders
    assert app.stats["mismatches"] == 0 and not app.switches.active(K9)
    clock[0] = until + 0.2                            # the lookup shows the fill now
    frame(books, clock)
    read_now(app, clock)
    assert app.stats["fills"] == 1 and app.stats["mismatches"] == 0
    assert app.q[SLUG] == 1.0 and oid not in app.orders
    read_now(app, clock)
    assert app.stats["fills"] == 1                    # booked once, not on every read


def test_w51_order_never_found_is_dropped_after_its_window_with_nothing_booked(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    hide(venue, oid, clock, until=math.inf)           # never shown again
    clock[0] += 4.0                                   # past the young period, before 10 s
    frame(books, clock)
    read_now(app, clock)
    assert oid in app.orders and app.stats["mismatches"] == 0
    pos = venue.positions_calls
    clock[0] += 7.0                                   # past ABSENT_DROP_S from its create
    frame(books, clock)
    read_now(app, clock)
    assert oid not in app.orders                      # dropped
    assert venue.positions_calls > pos                # and the positions were read to decide
    assert app.stats["fills"] == 0 and app.stats["mismatches"] == 0
    assert app.q.get(SLUG, 0.0) == 0.0 and not app.switches.active(K9)


def test_w51_a_fill_the_listing_hides_is_a_positions_gap_after_the_young_period(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    hide(venue, oid, clock, until=math.inf)
    venue.fill(oid)                                   # filled, never shown: the gap decides
    clock[0] += YOUNG_ORDER_S + 0.5
    frame(books, clock)
    read_now(app, clock)
    assert app.stats["mismatches"] == 1 and app.switches.active(K9)
    assert [f.t_src for f in app.fills] == ["ghost"]  # one ghost for the fill, not two
    assert oid not in app.orders


# ---- W5-2: an order left on a rolled window is reconciled ----------------------------------
def test_w52_order_left_on_a_rolled_window_is_reconciled_and_dropped(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock, 2)
    oid = venue.orders[0]["id"]
    roll(clock, venue, books)
    for _ in range(3):
        clock[0] += 1.0
        frame(books, clock, slug=SLUG2)
        run(app, clock)
    assert app.window.slug == SLUG2
    assert not [o for o in app.orders.values() if o.slug == SLUG]
    assert oid not in [o["id"] for o in venue.orders]


def test_w52_fill_racing_the_roll_cancel_is_booked_into_the_old_settlement(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock, 2)
    oid = venue.orders[0]["id"]
    real_cancel_all = venue.cancel_all

    async def fill_then_cancel(slugs=None):
        venue.fill(oid)                               # the fill lands just before the cancel
        return await real_cancel_all(slugs)
    venue.cancel_all = fill_then_cancel
    roll(clock, venue, books)
    clock[0] += 1.0
    frame(books, clock, slug=SLUG2)
    run(app, clock)                                   # the roll; the next read books the fill
    assert app.fills and app.fills[-1].slug == SLUG and app.fills[-1].qty == 1.0
    assert app.settle_pos[SLUG] == 1.0                # the late fill moved the settlement
    assert not [o for o in app.orders.values() if o.slug == SLUG]
    venue.market_doc = market(resolved_up=True)
    app.settle_due[SLUG] = clock[0] - 1
    asyncio.run(app._settlements(clock[0]))
    res = next(r for r in app.results if r["slug"] == SLUG)
    assert res["fills"] == 1 and res["up_won"] is True
    assert res["pnl"] == pytest.approx(1.0 - app.fills[-1].price, abs=1e-4)


# ---- W5-3: WIND DOWN never sends a taker order ---------------------------------------------
def _long_one(clock, venue, books, app):
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.q[SLUG] == 1.0


def _spy_flatten(app):
    calls = []

    async def spy(w, why, **kw):
        calls.append(why)
        return {"ok": False}
    app._flatten = spy
    return calls


@pytest.mark.parametrize("reason", ["stop requested (dashboard)", "interrupted (Ctrl-C)"])
def test_w53_stop_during_a_wind_down_never_flattens(env, reason):
    clock, venue, books, app = env
    _long_one(clock, venue, books, app)
    app.wind_down, app.flatten_on_stop, app.exit_reason = True, True, reason
    calls = _spy_flatten(app)
    n = len(venue.created)
    asyncio.run(app._shutdown_steps([], None))
    assert calls == []
    assert not [r for r in venue.created[n:] if not r["participateDontInitiate"]]


def test_w53_the_same_stop_without_a_wind_down_still_flattens(env):
    clock, venue, books, app = env
    _long_one(clock, venue, books, app)
    app.flatten_on_stop, app.exit_reason = True, "stop requested (dashboard)"
    calls = _spy_flatten(app)
    asyncio.run(app._shutdown_steps([], None))
    assert len(calls) == 1


def test_w53_the_flatten_button_still_works_during_a_wind_down(env):
    clock, venue, books, app = env
    _long_one(clock, venue, books, app)
    app.wind_down = True
    calls = _spy_flatten(app)
    app.flatten_request = True
    frame(books, clock)
    run(app, clock)
    assert len(calls) == 1


# ---- W5-4: a refill after a bust books -----------------------------------------------------
def test_w54_a_refill_to_the_busted_cumulative_quantity_books_again(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    now = clock[0]
    o = Order("X1", SLUG, "bid", 0.30, 1.0, 1.0, now, 0.30, intent="ORDER_INTENT_BUY_LONG")
    d1 = app._book_delta(o, 1.0, now)
    o.leaves = 0.0
    d2 = app._book_delta(o, -1.0, now)
    o.leaves = 1.0
    d3 = app._book_delta(o, 1.0, now)
    o.leaves = 0.0
    assert (d1, d2, d3) == (1.0, -1.0, 1.0)
    assert app.stats["fills"] == 2 and app.stats["busts"] == 1


# ---- W4-3: fewer empty open-order reads ----------------------------------------------------
def test_w43_only_a_fill_a_terminal_frame_or_a_reject_asks_for_a_read(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    app._force_reconcile = app._urgent_reconcile = False
    private(app, oid, "ORDER_STATE_NEW", "0")                       # a NEW ack
    assert not app._force_reconcile and not app._urgent_reconcile
    private(app, oid, "ORDER_STATE_PARTIALLY_FILLED", "0.5")        # a fill
    assert app._force_reconcile and app._urgent_reconcile
    app._force_reconcile = app._urgent_reconcile = False
    private(app, oid, "ORDER_STATE_CANCELED", "0")                  # terminal, not acked
    assert app._force_reconcile and not app._urgent_reconcile


def test_w43_an_idle_app_reads_the_listing_only_for_the_orphan_backstop(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])
    app.manual_pause = True                           # no ask after the fill: nothing sent
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert not app.orders                             # filled and booked
    n = venue.open_orders_calls
    for _ in range(10):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
    assert venue.open_orders_calls == n               # nothing tracked: no periodic read
    clock[0] += 61.0
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == n + 1           # the orphan backstop


def test_w43_tracked_orders_keep_the_periodic_read(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    assert app.orders
    n = venue.open_orders_calls
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert venue.open_orders_calls == n + 1


# ---- W4-4 and W4-5: cancels the venue has already finished ---------------------------------
def test_w44_a_cancel_ack_is_not_re_cancelled_while_a_terminal_frame_stands(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    asyncio.run(app._cancel(oid, "requote"))
    app._priv_final[oid] = ("ORDER_STATE_CANCELED", 0.0)     # terminal, not yet settled
    cancels = []
    real_cancel = venue.cancel

    async def spy(o, slug):
        cancels.append(o)
        await real_cancel(o, slug)
    venue.cancel = spy
    clock[0] += app.p.cancel_retry_s + 0.5            # the ack is older than the retry timer
    frame(books, clock, bid=0.60, ask=0.61)           # the quote is no longer wanted
    app._last_reconcile = app._last_pos_reconcile = clock[0]   # no read this loop
    app._force_reconcile = False
    run(app, clock)
    assert cancels == [] and oid in app.orders


def test_w44_a_terminal_frame_on_a_cancel_acked_order_books_now_and_frees_the_side(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)                                   # the venue fills it as we cancel
    asyncio.run(app._cancel(oid, "requote"))
    assert app.orders[oid].cancel_acked is not None
    private(app, oid, "ORDER_STATE_FILLED", "1", t=clock[0] + 0.006)
    assert oid not in app.orders and app.stats["fills"] == 1   # booked and dropped at once
    n = len(venue.created)
    clock[0] += 0.1
    frame(books, clock)
    run(app, clock)                                   # the side quotes again at once
    assert len(venue.created) == n + 1
    assert app.stats["fills"] == 1 and app.stats["mismatches"] == 0
    assert app.q[SLUG] == 1.0


def test_w44_cooldown_skips_are_counted_apart_from_throttled(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock, params=LiveParams(min_requote_ms=1500.0))
    frame(books, clock)
    app._last_place_t[(SLUG, "bid")] = clock[0] - 0.5     # a bid went out half a second ago
    run(app, clock, 2)
    assert venue.created == []
    assert app.stats["cooldown_skips"] >= 1
    assert app.stats["cooldown_skips"] == app.stats["throttled"]


# ---- W7-1, W7-4, W7-6, W3-9: KPI rows -------------------------------------------------------
def test_w71_a_window_row_keeps_the_arm_it_ran_under(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock,
                                 params=LiveParams(ab=(("min_requote_ms", 500.0),)))
    frame(books, clock)
    run(app, clock)
    assert app._arm == "A"
    roll(clock, venue, books)
    run(app, clock)
    assert app.window.slug == SLUG2 and app._arm == "B"   # the next window took arm B
    assert app._window_row(SLUG, clock[0], True, [], 0.0)["ab_arm"] == "A"
    assert app._window_row(SLUG2, clock[0], True, [], 0.0)["ab_arm"] == "B"


def test_w74_a_missing_mid_at_the_horizon_is_counted_and_written_not_dropped(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    recs = []
    app._write = lambda stream, rec, sync=False: recs.append(rec)
    t0 = clock[0]
    app._on_fill(Order("F1", SLUG, "bid", 0.40, 1.0, 1.0, t0, 0.40,
                       intent="ORDER_INTENT_BUY_LONG"), 1.0, t0)
    f = app.fills[-1]
    f.t = t0                                          # the marks run from the fill time
    clock[0] = t0 + 2.0                               # a one-sided book from here on
    books.on_frame(int(clock[0] * 1000), {"marketData": {
        "marketSlug": SLUG, "state": "MARKET_STATE_OPEN",
        "bids": [{"px": {"value": "0.40"}, "qty": "300"}], "offers": []}})
    clock[0] = t0 + 61.0
    app._markouts(clock[0])
    missing = {r["h"] for r in recs if r.get("kind") == "mark" and r.get("reason") == "no_mid"}
    assert missing == {"5", "30", "60"}               # the 1 s mark still had a mid (t0's frame)
    assert all(r["cents"] is None and r["mid"] is None for r in recs
               if r.get("reason") == "no_mid")
    assert app.stats["marks_no_mid"] == 3
    app._markouts(clock[0] + 1.0)
    assert app.stats["marks_no_mid"] == 3            # once per horizon


def test_w76_two_sided_time_needs_a_live_bid_and_ask(checked_env):
    clock, venue, books, app = checked_env
    frame(books, clock)
    run(app, clock)
    frame(books, clock)
    run(app, clock)                                   # the venue checks, then both sides
    app._after_tick(clock[0])
    for _ in range(3):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
        app._after_tick(clock[0])
    assert {o.side for o in app.orders.values()} == {"bid", "ask"}
    assert app._two_s > 0 and app._two_s <= app._quote_s
    k = app._kpis(clock[0])
    assert k["two_sided_s"] > 0 and k["two_sided_uptime"] <= k["quoting_uptime"]


def test_w76_a_one_sided_quote_is_not_two_sided(env):
    clock, venue, books, app = env                    # the convention is unverified: bid only
    frame(books, clock)
    run(app, clock)
    app._after_tick(clock[0])
    for _ in range(3):
        clock[0] += 1.0
        frame(books, clock)
        run(app, clock)
        app._after_tick(clock[0])
    assert app._quote_s > 0 and app._two_s == 0.0
    assert app._kpis(clock[0])["two_sided_uptime"] == 0.0


def test_w39_close_ours_reads_the_last_second_inside_the_window(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    seen = []
    app.feed.mean_prints = lambda last: (seen.append(last), K)[1]
    app._window_row(SLUG, clock[0], True, [], 0.0)
    assert seen == [app.window.end - 1]


# ---- W2-2: the band before the one-sided book (labels only) --------------------------------
def _old_reason(p, *, now, start, end, p_fair, mid, delta_c_per_bp, sigma_bp, h,
                nowcast_ok, resting=False):
    """no_quote_reason before 2026-12-08 (the one-sided check ahead of the band): the
    reference for the decision, which must not change."""
    left = end - now
    if now - start < p.min_seconds_after_open:
        return "too early in window"
    if left < p.stop_quoting_s:
        return "last seconds"
    near_50 = p.late_zone_lo < p_fair < p.late_zone_hi
    if left < p.late_zone_s and near_50:
        return "late zone"
    if not nowcast_ok and left < p.late_window_s and near_50:
        return f"nowcast off near 50c, last {p.late_window_s:g} s"
    if mid is None:
        return "one-sided book"
    m = round(abs(mid - 0.5), 9)
    margin = p.band_hysteresis if resting else 0.0
    if not p.min_abs_moneyness - margin <= m <= p.max_abs_moneyness + margin:
        return "outside moneyness band"
    if (abs(delta_c_per_bp) / 100 * sigma_bp * math.sqrt(p.our_reaction_p95_s)
            >= p.delta_latency_frac * h):
        return "delta/latency rule"
    return None


def test_w22_the_band_label_changes_and_the_decision_does_not():
    p = LiveParams()
    relabelled = 0
    for mid in [None, 0.05, 0.15, 0.3, 0.5, 0.7, 0.85, 0.95]:
        for p_fair in [0.05, 0.3, 0.5, 0.7, 0.95]:
            for resting in (False, True):
                for left, nowcast_ok, delta in ((200.0, True, 0.0), (20.0, False, 5.0),
                                                (2.0, True, 0.0)):
                    kw = dict(now=1300.0 - left, start=1000.0, end=1300.0, p_fair=p_fair,
                              mid=mid, delta_c_per_bp=delta, sigma_bp=1.0, h=0.02,
                              nowcast_ok=nowcast_ok, resting=resting)
                    old = _old_reason(p, **kw)
                    new = no_quote_reason(p, **kw)
                    assert (new is None) == (old is None)      # the decision is the same
                    if mid is not None:
                        assert new == old                      # labels unchanged with a mid
                    elif new != old:
                        relabelled += 1
                        assert (new, old) == ("outside moneyness band", "one-sided book")
    assert relabelled > 0


# ---- W5-5: a position carried in by a restart counts in the window's worst-case loss -------

def test_w55_carried_position_counts_in_window_loss(env):
    clock, venue, books, app = env
    frame(books, clock)                                    # bid 0.73, ask 0.75 by default
    run(app, clock)
    base = app.window_loss(SLUG)
    mid = app.books.get(SLUG).mid
    app.q[SLUG] = 3.0                                      # long 3 this run did not open
    assert app.window_loss(SLUG) == pytest.approx(base + 3.0 * mid)
    app.q[SLUG] = -2.0                                     # short 2 carried: pays 1 at worst
    assert app.window_loss(SLUG) == pytest.approx(base + 2.0 * (1.0 - mid))


def test_w55_this_runs_own_fills_are_not_counted_twice(env):
    clock, venue, books, app = env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    venue.fill(oid)
    read_now(app, clock)
    assert app.window_fills[SLUG]
    assert app._carried_loss(SLUG, app.window_fills[SLUG]) == pytest.approx(0.0)


def test_w55_carried_position_without_a_mid_is_worth_a_dollar_a_contract(env):
    clock, venue, books, app = env
    app.q[SLUG] = 2.0
    assert app._carried_loss(SLUG, []) == pytest.approx(2.0)
