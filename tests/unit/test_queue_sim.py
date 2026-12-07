import polars as pl
import pytest

from census.queue_sim import SimParams, fills_frame, simulate_window, summarize

WS = 1_000_000          # window start (s)
T0 = WS * 1000 + 10_000  # first book frame (ms)


def _books(rows):
    return pl.DataFrame([{"server_ms": t, "best_bid": bb, "best_ask": ba,
                          "bid_px": [bb], "bid_sz": [bs], "ask_px": [ba], "ask_sz": [as_]}
                         for t, bb, bs, ba, as_ in rows])


def _fills(rows):
    return pl.DataFrame([{"ts_ns": t * 1_000_000, "price": p, "qty": q, "taker_buys_up": b}
                         for t, p, q, b in rows])


def test_back_of_queue_fills_trade_through_and_requote():
    books = _books([
        (T0, 0.50, 100, 0.51, 50),
        (T0 + 700, 0.50, 40, 0.51, 50),
        (T0 + 750, 0.50, 20, 0.51, 50),    # cancels ahead: our queue shrinks to 20
        (T0 + 2000, 0.49, 30, 0.50, 10),   # touch moves: both orders requote
    ])
    fills = _fills([
        (T0 + 100, 0.50, 500, False),      # before our order rests: ignored
        (T0 + 500, 0.50, 60, False),       # eats 60 of the 100 ahead of our bid
        (T0 + 600, 0.50, 50, False),       # 40 ahead left, 10 more: our bid fills
        (T0 + 800, 0.52, 5, True),         # through our 0.51 ask: fills
        (T0 + 1000, 0.50, 15, False),      # new bid rested at T0+850 behind 20: no fill
        (T0 + 1100, 0.50, 10, False),      # 5 + 10 > 20 ahead: fills
    ])
    out = simulate_window(books, fills, WS, WS + 300, SimParams(latency_ms=250))
    got = [(f.maker_buys_up, f.price, f.qty, f.ts_ns // 1_000_000 - T0) for f in out]
    assert got == [(True, 0.50, 1.0, 600), (False, 0.51, 1.0, 800), (True, 0.50, 1.0, 1100)]


def test_no_quotes_outside_target_or_near_the_end():
    books = _books([(T0, 0.85, 100, 0.86, 100)])
    fills = _fills([(T0 + 1000, 0.85, 1000, False)])
    assert simulate_window(books, fills, WS, WS + 300, SimParams()) == []
    late = WS * 1000 + 290_000  # 10 s left
    books = _books([(late, 0.50, 1, 0.51, 1)])
    fills = _fills([(late + 1000, 0.50, 1000, False)])
    assert simulate_window(books, fills, WS, WS + 300, SimParams()) == []


def test_summarize_pnl_to_settlement():
    sim = fills_frame(simulate_window(
        _books([(T0, 0.50, 0, 0.51, 0)]),
        _fills([(T0 + 500, 0.50, 1, False), (T0 + 600, 0.51, 1, True)]),
        WS, WS + 300, SimParams()))
    res = summarize(sim, pl.DataFrame({"window_start": [WS], "up_won": [True]}), 100, 1)
    # bought Up at 0.50 (+0.50), sold Up at 0.51 (-0.49): +0.01 over 2 contracts
    assert res.fills == 2 and res.edge.pnl == pytest.approx(0.01)
    assert res.edge.shares == 2.0
