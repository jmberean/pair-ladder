"""Codex audit #23, #24 and #26: sim fill limits, print-volume bounds, and as-of K."""

from __future__ import annotations

import dataclasses

import pytest

from backtest.sim import BacktestConfig, LatencyModel, simulate_window
from ledger.fees import us_taker_fee
from strategy.live.params import LiveParams
from strategy.live.risk import Risk
from tests.unit.test_backtest import (
    _books_df,
    _fills_df,
    _flat_prints,
    _plan_cfg,
    _plan_params,
)

WS, WE = 1_000_000, 1_000_300
T0 = WS * 1000


def _plan_window_prints():
    prints = _flat_prints(WS, WS + 400, level=50_020.0, wobble=0.5)
    spot = sorted((s * 1000 + off, prints[s]) for s in range(WS - 120, WS + 301)
                  for off in (0, 250, 500, 750))
    return prints, spot


def _steady_book_rows(stop_ms: int | None = None, until_s: int = 300) -> list[dict]:
    """One frame a second: bid 0.74 x1 with 0.70 x9 behind it, ask 0.76. From `stop_ms` on (a
    frame is added at exactly that time), the 0.74 touch is gone: best bid 0.70."""
    times = sorted({s * 1000 for s in range(0, until_s + 1)} | ({stop_ms} if stop_ms else set()))
    rows = []
    for ms in times:
        if stop_ms is not None and ms >= stop_ms:
            rows.append({"server_ms": T0 + ms, "best_bid": 0.70, "best_ask": 0.76,
                         "bid_px": [0.70], "bid_sz": [9.0], "ask_px": [0.76], "ask_sz": [10.0]})
        else:
            rows.append({"server_ms": T0 + ms, "best_bid": 0.74, "best_ask": 0.76,
                         "bid_px": [0.74, 0.70], "bid_sz": [1.0, 9.0], "ask_px": [0.76],
                         "ask_sz": [10.0]})
    return rows


def _run_flatten(books_rows: list[dict], cfg: BacktestConfig, print_px: float = 0.73):
    """Long 3 from a bid fill at 0.73 (our quote, one tick behind the 0.74 touch), then the
    T-90 flatten."""
    prints, spot = _plan_window_prints()
    params = cfg.params
    return simulate_window(
        _books_df(books_rows), _fills_df([(T0 + 10_000, print_px, 3.0, False)]),
        window_start=WS, window_end=WE, k=50_000.0, up_won=False,
        index_prints=prints, spot_updates=spot, config=cfg, risk=Risk(params),
    )


def _flatten_cfg() -> BacktestConfig:
    return dataclasses.replace(_plan_cfg(_plan_params()), flatten_at_s=90.0)


# ---- #23: the T-90 flatten is one limit order at the touch -------------------------------


def test_forced_flatten_does_not_walk_below_its_touch_limit() -> None:
    """The touch that the flatten sells into (bid 0.74) leaves before arrival, and deeper bids
    (0.70) remain. Live's limit at 0.74 fills nothing there; the old sim walked to 0.70."""
    rows = _steady_book_rows(stop_ms=210_100)          # touch gone 100 ms after the decision
    res = _run_flatten(rows, _flatten_cfg())
    exits = [f for f in res.fills if f.is_exit]
    assert exits == []
    assert res.exit_contracts == pytest.approx(0.0)


def test_forced_flatten_fills_at_touch_and_leaves_the_remainder() -> None:
    """Touch 1 contract at 0.74: fill 1 at 0.74, the remaining 2 are unfilled (one order)."""
    res = _run_flatten(_steady_book_rows(), _flatten_cfg())
    exits = [f for f in res.fills if f.is_exit]
    assert [(f.price, f.qty) for f in exits] == [pytest.approx((0.74, 1.0))]


def test_forced_flatten_commission_is_rounded_once_per_order() -> None:
    """Two levels above the 0.74 limit at arrival (0.80 x2, 0.77 x1): one order, one fee on its
    total 3 contracts at the average price, 0.05. Rounding each level alone gives 0.06."""
    rows = _steady_book_rows(stop_ms=210_100)
    for r in rows:
        if r["server_ms"] >= T0 + 210_100:
            r.update({"best_bid": 0.80, "bid_px": [0.80, 0.77], "bid_sz": [2.0, 1.0]})
    cfg = dataclasses.replace(_flatten_cfg(),
                              params=_plan_params(api_taker_theta=0.11, taker_rebate=0.0))
    cfg = dataclasses.replace(cfg, flatten_at_s=90.0)
    res = _run_flatten(rows, cfg)
    exits = [f for f in res.fills if f.is_exit]
    assert sum(f.qty for f in exits) == pytest.approx(3.0)
    vwap = sum(f.price * f.qty for f in exits) / sum(f.qty for f in exits)
    theta = cfg.params.api_taker_theta
    expected = float(us_taker_fee(f"{theta}", "3.000000", f"{vwap:.6f}")) * (
        1.0 - cfg.params.taker_rebate)
    assert expected == pytest.approx(0.05)
    assert sum(f.fee_usd for f in exits) == pytest.approx(expected)


# ---- #24: a print fills at most its own volume ---------------------------------------------


def test_through_fill_is_bounded_by_the_print_volume() -> None:
    """A 1-contract sell at 0.49 goes through our 10-contract bid at 0.50. It fills 1, not 10:
    the audit's example, where the old through branch filled every leaf."""
    cfg = BacktestConfig(
        params=LiveParams(size=10.0, q_max=50.0),
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        strategy_mode="naive_touch",
    )
    books = _books_df([
        {"server_ms": T0 + 0, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [100.0], "ask_px": [0.51], "ask_sz": [100.0]},
        {"server_ms": T0 + 1000, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [100.0], "ask_px": [0.51], "ask_sz": [100.0]},
    ])
    res = simulate_window(books, _fills_df([(T0 + 1500, 0.49, 1.0, False)]),
                          window_start=WS, window_end=WE, k=50_000.0, up_won=True, config=cfg)
    assert sum(f.qty for f in res.fills) == pytest.approx(1.0)
    assert all(f.trade_through for f in res.fills)


def test_same_millisecond_post_trade_book_moves_the_queue_once() -> None:
    """Our bid sits behind 5 contracts. A 3-contract sell prints at 0.50 at t, and the venue
    book recorded at the same millisecond already shows 2 left (post-trade). The queue moves
    5 -> 2 once, so the print fills nothing. The old order applied the book's shrink first and
    then the print, which filled 1."""
    cfg = BacktestConfig(
        params=LiveParams(size=10.0, q_max=50.0),
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        strategy_mode="naive_touch",
    )
    books = _books_df([
        {"server_ms": T0 + 0, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [5.0], "ask_px": [0.51], "ask_sz": [100.0]},
        {"server_ms": T0 + 1500, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [2.0], "ask_px": [0.51], "ask_sz": [100.0]},
    ])
    res = simulate_window(books, _fills_df([(T0 + 1500, 0.50, 3.0, False)]),
                          window_start=WS, window_end=WE, k=50_000.0, up_won=True, config=cfg)
    assert sum(f.qty for f in res.fills) == pytest.approx(0.0)


# ---- #26: as-of K ----------------------------------------------------------------------------


def test_k_stamp_delay_blocks_quotes_until_the_stamp() -> None:
    prints, spot = _plan_window_prints()
    cfg = dataclasses.replace(_plan_cfg(_plan_params()), k_stamp_delay_s=45.0)
    res = simulate_window(_books_df(_steady_book_rows()), _fills_df([]),
                          window_start=WS, window_end=WE, k=50_020.0, up_won=False,
                          index_prints=prints, spot_updates=spot, config=cfg,
                          risk=Risk(cfg.params))
    assert res.reason_seconds.get("K not stamped yet", 0.0) == pytest.approx(45.0, abs=0.5)
    assert res.reason_seconds.get("quoting", 0.0) > 0.0
    assert res.orders_placed >= 1


def test_k_stamp_default_is_the_old_replay() -> None:
    prints, spot = _plan_window_prints()
    cfg = _plan_cfg(_plan_params())
    assert cfg.k_stamp_delay_s is None
    res = simulate_window(_books_df(_steady_book_rows()), _fills_df([]),
                          window_start=WS, window_end=WE, k=50_020.0, up_won=False,
                          index_prints=prints, spot_updates=spot, config=cfg,
                          risk=Risk(cfg.params))
    assert "K not stamped yet" not in res.reason_seconds


def test_k_mismatch_veto_blocks_the_window() -> None:
    """Proxy opening average is ~50,020; the stamped K 50,000 is 4 bp away, over the 1 bp
    threshold, so with the veto on nothing is quoted (live's K-mismatch check)."""
    prints, spot = _plan_window_prints()
    params = _plan_params(k_match_bp=1.0)
    cfg = dataclasses.replace(_plan_cfg(params), k_match_veto=True)
    res = simulate_window(_books_df(_steady_book_rows()), _fills_df([]),
                          window_start=WS, window_end=WE, k=50_000.0, up_won=False,
                          index_prints=prints, spot_updates=spot, config=cfg,
                          risk=Risk(params))
    assert res.orders_placed == 0
    assert res.reason_seconds.get("K mismatch", 0.0) > 0.0
