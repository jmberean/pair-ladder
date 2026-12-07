"""Drills for market-data faults: stale or missing books, feed staleness, venue halts, shocks,
a lost market stream and an event-loop stall."""

import asyncio
import time
import types

from strategy.live import app as app_module
from strategy.live.params import LiveParams

HALTED = "MARKET_STATE_HALTED"


def test_k1_stale_venue_book_cancels_everything_and_sends_nothing_while_stale(rig):
    """Kill switch #1 (feed stale, venue book): a book older than 1 s cancels the market's
    quotes, and nothing is sent until a fresh book frame arrives."""
    rig.quote()
    rig.advance(1.5)                      # no frame: the venue book is 1.5 s old
    rig.tick()
    assert rig.venue.orders == []
    assert rig.app.decision.reason.startswith("venue book")
    rig.assert_held(ticks=5, keep_book=False)


def test_k1_stale_book_recovery_waits_five_seconds_of_health(rig):
    """Kill switch #1 reset (plan 7.6: auto after 5 s healthy): once the venue book is fresh
    again, the first new quote waits until it has been healthy for 5 s."""
    rig.quote()
    rig.advance(1.5)
    rig.tick()
    assert rig.venue.orders == []
    rig.frame()                           # fresh again
    rig.tick()
    assert rig.venue.orders == [], "quoted on the first fresh frame, before 5 s healthy"
    rig.advance(4.0)
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [], "quoted before 5 s healthy"
    rig.advance(1.1)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


def test_k1_print_without_a_book_frame_cancels_quotes(rigs):
    """Kill switch #1 (plan 7.1: a trade print with no book frame within 1 s marks the book
    stale). The book's own 1 s age rule is relaxed here, so the print rule is what fires."""
    rig = rigs(params=LiveParams(book_stale_s=5.0, print_without_book_s=1.0))
    rig.quote()
    rig.advance(0.2)
    rig.print_trade()                     # a print at +0.2 s, no frame after it
    rig.advance(1.5)                      # the book is 1.7 s old: under the 5 s age rule
    rig.tick()
    assert rig.venue.orders == []
    assert rig.app.decision.reason == "trade print with no book update"
    rig.assert_held(ticks=3, keep_book=False)


def test_k1_stale_index_or_spot_feed_cancels_quotes_and_holds(rig):
    """Kill switch #1 (feed stale, index and spot): a stale nowcast cancels the quotes and
    nothing is sent while the feed stays stale."""
    rig.quote()
    rig.feed.stale_reason = "spot nowcast stale"
    rig.advance(0.3)
    rig.tick()
    assert rig.venue.orders == [] and rig.app.decision.reason == "spot nowcast stale"
    rig.assert_held(ticks=5)


def test_k5_venue_halt_cancels_everything_and_resumes_when_the_market_is_open(rig):
    """Kill switch #5 (venue mode): a halted market cancels every quote and quoting resumes
    by itself when the market is open again."""
    rig.quote()
    rig.advance(0.2)
    rig.frame(state=HALTED)
    rig.tick()
    assert rig.venue.orders == [] and rig.app.decision.reason == "market halted"
    for _ in range(4):
        rig.advance(0.2)
        rig.frame(state=HALTED)
        rig.tick()
        assert rig.venue.created[1:] == [], "a quote was sent while the market is halted"
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


def test_spot_shock_cancels_everything_and_clears_when_the_move_passes(rig):
    """Plan 7.6 spot shock (a table limit, not a numbered kill switch): a move above 4 sigma
    over 5 s cancels all quotes; quoting returns by itself once the move has passed."""
    rig.quote()
    rig.feed.shock_bp = 50.0              # sigma is 0.7 bp per root second: limit near 6.3 bp
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.app.decision.shock and rig.app.decision.halt == "spot shock"
    assert rig.venue.orders == []
    rig.feed.shock_bp = 0.0               # the move is now out of the window
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


def test_a_sweep_that_takes_our_quote_is_booked_as_a_fill_and_trips_nothing(rig):
    """Kill switches #9 (reconciliation) and #11 (balance) stay armed: a book sweep fills
    our resting bid at the venue, and the next open-order reconcile books that fill, so the
    position and the cash agree with the venue."""
    rig.quote()
    rig.venue.fill(rig.venue.orders[0]["id"])     # the sweep takes our bid
    rig.advance(5.1)
    rig.frame(bid=0.60, ask=0.62)         # below our fair value, so no exit takes the spread
    rig.tick()
    assert rig.app.stats["fills"] == 1 and rig.app.q[rig.slug()] == 1.0
    assert rig.app.stats["exits"] == 0 and rig.app.fills[-1].side == "bid"
    assert not rig.switch("k9_reconciliation")["tripped"]
    assert not rig.switch("k11_balance")["tripped"]
    assert rig.app.cashm.last.status == "explained"


def test_market_stream_loss_cancels_quotes_and_nothing_is_sent_while_it_is_down(rig):
    """Kill switches #1 and #13 (lost market data): with no frames and no prints the venue
    book goes stale and every quote is cancelled; nothing new is sent while the stream is
    down. (The app has no separate session-lost switch; staleness is the trigger.)"""
    rig.quote()
    rig.advance(3.0)
    rig.tick()
    assert rig.venue.orders == [] and "venue book" in rig.app.decision.reason
    rig.assert_held(ticks=5, keep_book=False)


def test_fills_are_still_booked_while_the_market_stream_is_down(rig):
    """Kill switch #9 (reconciliation), no private stream: the app takes fills from the REST
    open-order reconcile, which runs every 5 s whatever the market data is doing. A fill
    with the stream down is booked on the next reconcile and the position matches the venue."""
    rig.quote()
    rig.venue.fill(rig.venue.orders[0]["id"])
    rig.advance(5.1)                      # no frames
    rig.tick()
    assert rig.app.stats["fills"] == 1 and rig.app.q[rig.slug()] == 1.0
    assert rig.venue.orders == []
    assert not rig.switch("k9_reconciliation")["tripped"]


def test_k13_loop_stall_cancels_every_quote_then_the_loop_requotes(rig, monkeypatch):
    """Kill switch #13 (watchdog, event-loop stall above 250 ms): the loop cancels the
    window's quotes, and the normal loop requotes once the stall is over (not latched)."""
    rig.quote()
    n_before = len(rig.venue.calls)
    lag_clock = iter([0.0, 0.35])         # the second read is 350 ms after the first
    monkeypatch.setattr(app_module, "time", types.SimpleNamespace(
        time=time.time, perf_counter=time.perf_counter,
        monotonic=lambda: next(lag_clock, 0.35)))
    tick = rig.app.tick

    async def one_loop_then_stop(now):
        await tick(now)
        rig.app.stop_request = True

    rig.app.tick = one_loop_then_stop
    asyncio.run(rig.app.run(duration_s=None))
    assert rig.app.stats["watchdog"] == 1
    after = rig.venue.calls[n_before:]
    assert after[0] == "balances"                  # run() reads the balance first
    # cancel-all, then (Dec 7 live run 3) a reconcile reads the cancelled order's cumQuantity
    # before the loop requotes: the venue's cancel-all reply can list a just-filled order
    assert after[1] == "cancel_all", after
    first_create = after.index("create")
    assert "open_orders" in after[2:first_create] and "order" in after[2:first_create], after
    assert len(rig.venue.created) == 2
