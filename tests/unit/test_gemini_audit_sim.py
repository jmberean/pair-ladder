"""Gemini audit #6: the sim's win lock latches for the window, as live `_locked` does."""

from __future__ import annotations

import dataclasses

import pytest

from backtest.sim import simulate_window
from strategy.live.risk import Risk
from tests.unit.test_audit_sim_fills import (
    T0,
    WE,
    WS,
    _flatten_cfg,
    _plan_window_prints,
    _run_flatten,
    _steady_book_rows,
)
from tests.unit.test_backtest import (
    _books_df,
    _fills_df,
    _plan_cfg,
    _plan_params,
)


def _book(ms: int, bid: float, ask: float) -> dict:
    return {"server_ms": T0 + ms, "best_bid": bid, "best_ask": ask,
            "bid_px": [bid, round(bid - 0.04, 2)], "bid_sz": [1.0, 9.0],
            "ask_px": [ask, round(ask + 0.04, 2)], "ask_sz": [1.0, 9.0]}


def _win_then_losing_round_trip(lock_win_c: float):
    """The lock fires on a win (buy 5 at ~0.73, sell 5 at ~0.77, +20c). At 20.05 s a sell print
    fills our bid still in the cancel race, and the window is long again. The book then drops
    to 0.68/0.72, and the close sells at ~0.72: cash back to ~15c, below a lock of 18c. At 100 s
    a sell print at 0.50 would fill any bid quoted after the close."""
    books = _books_df([_book(s * 1000, 0.74 if s < 30 else 0.68,
                             0.76 if s < 30 else 0.72) for s in range(0, 301)])
    prints, spot = _plan_window_prints()
    cfg = dataclasses.replace(_plan_cfg(_plan_params(size=5.0, lock_win_c=lock_win_c)),
                              lock_win_c=lock_win_c)
    fills = _fills_df([
        (T0 + 10_000, 0.60, 5.0, False),    # our bid fills: long 5
        (T0 + 20_000, 0.90, 5.0, True),     # our ask fills: flat, +20c (the lock fires)
        (T0 + 20_050, 0.60, 5.0, False),    # in-flight: our bid fills during the cancel race
        (T0 + 30_000, 0.50, 5.0, False),    # holding and latched: an opening bid must not fill
        (T0 + 40_000, 0.90, 5.0, True),     # losing close at ~0.72: back to flat, ~15c
        (T0 + 100_000, 0.50, 5.0, False),   # would fill an opening bid if quoting resumed
    ])
    return simulate_window(books, fills, window_start=WS, window_end=WE, k=50_000.0,
                           up_won=False, index_prints=prints, spot_updates=spot,
                           config=cfg, risk=Risk(cfg.params))


def test_latched_win_lock_quotes_nothing_opening_after_a_losing_close() -> None:
    res = _win_then_losing_round_trip(lock_win_c=18.0)
    cash_c = 100 * sum((-1 if f.maker_buys_up else 1) * f.price * f.qty - f.fee_usd
                       for f in res.fills)
    assert cash_c < 18.0 - 1e-9        # the lock condition no longer holds
    race = [f for f in res.fills if f.in_cancel_race]
    assert race and race[0].maker_buys_up   # the in-flight fill happened
    after_in_flight = (T0 + 20_050) * 1_000_000
    after_close = (T0 + 40_000) * 1_000_000
    # Holding after the latch: only the reducing ask rests, so the 30 s bid print fills nothing.
    held = [f for f in res.fills if f.maker_buys_up and after_in_flight < f.ts_ns <= after_close]
    assert held == []
    assert [f for f in res.fills if f.maker_buys_up and f.ts_ns > after_close] == []
    assert res.reason_seconds.get("locked: flat", 0.0) >= 250.0


def test_without_a_lock_the_same_round_trip_reopens_quoting() -> None:
    """Control: lock_win_c = 0 never latches, so the bid quoted after the close fills at 100 s.
    The latch is the only thing that differs."""
    res = _win_then_losing_round_trip(lock_win_c=0.0)
    after_close = (T0 + 40_000) * 1_000_000
    assert [f for f in res.fills if f.maker_buys_up and f.ts_ns > after_close]
    assert res.reason_seconds.get("locked: flat", 0.0) == pytest.approx(0.0)


def test_lock_zero_result_is_unchanged_on_the_flatten_fixture() -> None:
    """Golden values from the sim before the latch (025ba1d): with lock_win_c = 0 the existing
    flatten fixture gives the same fills, P&L, order count and time in each state."""
    res = _run_flatten(_steady_book_rows(), _flatten_cfg())
    assert [(f.maker_buys_up, f.price, f.qty, f.is_exit) for f in res.fills] == [
        (True, 0.73, 3.0, False), (False, 0.74, 1.0, True)]
    assert res.net_settlement_pnl == pytest.approx(-1.453)
    assert res.orders_placed == 23
    assert res.cancels_sent == 23
    assert res.reason_seconds == pytest.approx({
        "flattened: no quotes": 90.0, "quoting": 207.0, "too early in window": 3.0})
