"""Drills for kill switch 14 (loss limits, plan 7.6): the window's worst-case loss stops the
window, and the day's loss stops the trading day (17:00 ET)."""

import dataclasses
from datetime import datetime
from zoneinfo import ZoneInfo

from strategy.live.params import LiveParams
from tests.fault.conftest import BASE, STEP, start_for

K14_WINDOW = "k14_window_loss"
K14_DAY = "k14_day_loss"


def test_k14_window_loss_over_the_limit_stops_the_window_until_it_rolls(rig):
    """Kill switch #14 (window worst-case loss, plan 7.6): a bid fills, so the window carries
    its cost. With the window limit at 0.5 USD (tightened after the quote, which the window
    limit would otherwise have blocked), the window stops: every quote is cancelled and nothing
    is sent. The stop clears when the window rolls."""
    rig.quote()
    oid = rig.venue.orders[0]["id"]
    rig.venue.fill(oid)                                       # long 1 at the bid
    rig.app.p = dataclasses.replace(rig.app.p, l_w_usd=0.5)   # the window limit, tightened
    rig.advance(5.1)
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    k14 = rig.switch(K14_WINDOW)
    assert k14["state"] == "latched" and "window worst-case loss" in k14["detail"], k14
    assert rig.venue.orders == [] and K14_WINDOW in (rig.app.decision.halt or "")
    rig.assert_held(ticks=3)
    old = rig.slug()
    end = start_for(old) + STEP
    rig.clock[0] = end + 1.0                                  # the window rolls
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    assert rig.switch(K14_WINDOW)["state"] == "armed"
    assert K14_WINDOW not in (rig.app.decision.halt or "")


def test_k14_daily_loss_over_the_limit_stops_the_day_until_the_next_trading_day(rigs):
    """Kill switch #14 (daily loss, plan 7.6): a long bought at the quote settles Down, so the
    day is down by its cost. At 0.5 USD the day stops: the next window is not quoted. The stop
    clears at the next trading day (17:00 ET), when the day's loss starts again from zero."""
    rig = rigs(params=LiveParams(l_d_usd=0.5))
    rig.quote()
    rig.venue.fill(rig.venue.orders[0]["id"])                 # long 1
    rig.advance(5.1)
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    old = rig.slug()
    end = start_for(old) + STEP
    rig.clock[0] = end + 1.0
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    rig.clock[0] = end + 21.0
    rig.venue.settle(old, up_won=False, lag=False)            # the long pays nothing
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()                                                # the old window settles
    k14 = rig.switch(K14_DAY)
    assert k14["state"] == "latched" and "day loss" in k14["detail"], k14
    rig.clock[0] = end + 1.0 + STEP                           # the next window: still halted
    rig.frame()
    rig.assert_held(ticks=3)
    next_day = datetime(2026, 11, 30, 17, 0, tzinfo=ZoneInfo("America/New_York")).timestamp()
    assert next_day > BASE, "the drill's trading day must come after the drill's start"
    rig.clock[0] = next_day + 5.0                             # the trading day has rolled
    rig.frame()
    rig.tick()
    assert rig.switch(K14_DAY)["state"] == "armed", rig.switch(K14_DAY)
    # the day's loss starts from zero: only the cost of what rests now counts. (A resting bid
    # worth more than l_d_usd trips the limit again by design: the plan counts open risk.)
    assert rig.app._day_cash == rig.app.cash
    assert rig.app._day_loss() == rig.app.g.resting_cost + sum(rig.app.g.pending)
