from __future__ import annotations

import polars as pl
import pytest

from census.e3_analysis import (
    attribute_window,
    compare_side_modes,
    peak_abs_inventory,
    run_e3_sweep,
    simulate_window_capped,
    summarize_attribution,
)
from census.maker_census import CensusParams
from census.queue_sim import SimFill, SimParams, fills_frame, simulate_window, summarize
from census.us_sides import infer_sides
from config.loader import Product

WS = 1_000_000           # window start (s)
T0 = WS * 1000 + 10_000  # first book frame (ms)
S = 1_000_000_000        # 1 s in ns


def _books(rows):
    return pl.DataFrame(
        [
            {
                "slug": "w1",
                "server_ms": t,
                "best_bid": bb,
                "best_ask": ba,
                "bid_px": [bb],
                "bid_sz": [bs],
                "ask_px": [ba],
                "ask_sz": [as_],
            }
            for t, bb, bs, ba, as_ in rows
        ]
    )


def _fills(rows):
    return pl.DataFrame(
        [
            {"slug": "w1", "ts_ns": t * 1_000_000, "price": p, "qty": q, "taker_buys_up": b}
            for t, p, q, b in rows
        ]
    )


# ---- 1. Section 4.1 P&L attribution -------------------------------------------------------


def test_attribute_window_fifo_identity_and_position_flip():
    # Buy 10 @ 0.50, sell 15 @ 0.52 (closes 10 @ +2c, opens short 5 @ 0.52),
    # buy 2 @ 0.49 (closes 2 of short @ +3c, leaves short 3 @ 0.52).
    fills = [
        SimFill(WS, 1, True, 0.50, 10.0),
        SimFill(WS, 2, False, 0.52, 15.0),
        SimFill(WS, 3, True, 0.49, 2.0),
    ]
    for up_won, pay in ((True, 1.0), (False, 0.0)):
        a = attribute_window(fills, WS, up_won)
        assert a.total_contracts == pytest.approx(27.0)
        assert a.round_trip_pairs == pytest.approx(12.0)
        assert a.round_trip_contracts == pytest.approx(24.0)
        assert a.leftover_contracts == pytest.approx(3.0)
        assert a.round_trip_contracts + a.leftover_contracts == pytest.approx(a.total_contracts)
        # FIFO RT P&L: 10*(0.52-0.50) + 2*(0.52-0.49) = 0.20 + 0.06 = 0.26
        assert a.round_trip_pnl == pytest.approx(0.26)
        # Leftover: short 3 @ 0.52 -> 3*(0.52 - pay)
        assert a.leftover_pnl == pytest.approx(3.0 * (0.52 - pay))
        assert a.round_trip_pnl + a.leftover_pnl == pytest.approx(a.settlement_pnl)
        # Short leftover wins iff Up loses
        assert a.leftover_win_contracts == pytest.approx(0.0 if up_won else 3.0)


def test_attribute_window_fifo_separates_early_spread_from_late_toxic_leftover():
    # Buy 1 @ 0.50, sell 1 @ 0.51 (clean +1c round trip), then buy 1 @ 0.60 and Up loses.
    fills = [
        SimFill(WS, 10, True, 0.50, 1.0),
        SimFill(WS, 20, False, 0.51, 1.0),
        SimFill(WS, 30, True, 0.60, 1.0),
    ]
    a = attribute_window(fills, WS, up_won=False)
    assert a.round_trip_pnl == pytest.approx(0.01)
    assert a.leftover_pnl == pytest.approx(-0.60)
    assert a.settlement_pnl == pytest.approx(-0.59)
    assert a.round_trip_pnl + a.leftover_pnl == pytest.approx(a.settlement_pnl)
    assert a.leftover_win_contracts == 0.0


def test_summarize_attribution_matches_queue_sim_and_leftover_win_rate():
    # 5 windows: 2 winning leftovers (total 38 contracts), 3 losing leftovers (total 62 contracts)
    # -> exact 38.0% leftover win rate (62% losers, matching v1 reference example).
    markets = pl.DataFrame(
        {
            "window_start": [WS + i * 300 for i in range(5)],
            "up_won": [True, True, False, False, False],
        }
    )
    fills = [
        # Window 0: RT 50 @ +1c + leftover long 19 @ 0.50 (wins: +9.50)
        SimFill(WS, 1, True, 0.50, 50.0),
        SimFill(WS, 2, False, 0.51, 50.0),
        SimFill(WS, 3, True, 0.50, 19.0),
        # Window 1: leftover long 19 @ 0.50 (wins: +9.50)
        SimFill(WS + 300, 1, True, 0.50, 19.0),
        # Window 2: RT 50 @ +1c + leftover long 20 @ 0.50 (loses: -10.00)
        SimFill(WS + 600, 1, True, 0.50, 50.0),
        SimFill(WS + 600, 2, False, 0.51, 50.0),
        SimFill(WS + 600, 3, True, 0.50, 20.0),
        # Window 3: leftover long 21 @ 0.50 (loses: -10.50)
        SimFill(WS + 900, 1, True, 0.50, 21.0),
        # Window 4: leftover long 21 @ 0.50 (loses: -10.50)
        SimFill(WS + 1200, 1, True, 0.50, 21.0),
    ]
    summary = summarize_attribution(fills, markets, reps=500, seed=42)
    qsim = summarize(fills_frame(fills), markets, reps=500, seed=42)

    assert summary.max_identity_error < 1e-12
    assert summary.total_edge.edge_c == pytest.approx(qsim.edge.edge_c)
    assert summary.total_edge.lo_c == pytest.approx(qsim.edge.lo_c)
    assert summary.total_edge.hi_c == pytest.approx(qsim.edge.hi_c)
    assert summary.round_trip_share + summary.leftover_share == pytest.approx(1.0)
    assert summary.round_trip_contrib.edge_c + summary.leftover_contrib.edge_c == pytest.approx(
        summary.total_edge.edge_c
    )
    assert summary.round_trip_capture_per_pair.edge_c == pytest.approx(1.0)
    assert summary.round_trip_capture_per_contract.edge_c == pytest.approx(0.5)
    assert summary.leftover_win_rate.edge_c == pytest.approx(38.0)


# ---- 2. Inventory cap & latency/size monotonicity -----------------------------------------


def test_simulate_window_capped_matches_uncapped_when_none():
    books = _books([
        (T0, 0.50, 100, 0.51, 50),
        (T0 + 700, 0.50, 40, 0.51, 50),
        (T0 + 750, 0.50, 20, 0.51, 50),
        (T0 + 2000, 0.49, 30, 0.50, 10),
    ])
    fills = _fills([
        (T0 + 100, 0.50, 500, False),
        (T0 + 500, 0.50, 60, False),
        (T0 + 600, 0.50, 50, False),
        (T0 + 800, 0.52, 5, True),
        (T0 + 1000, 0.50, 15, False),
        (T0 + 1100, 0.50, 10, False),
    ])
    sp = SimParams(size=1.0, latency_ms=250)
    assert simulate_window_capped(books, fills, WS, WS + 300, sp, q_max=None) == simulate_window(
        books, fills, WS, WS + 300, sp
    )


def test_inventory_cap_pulls_increasing_side_and_re_enables_after_unwind():
    # Quote size 10 with q_max = 15:
    # 1st bid fill: +10 (q=+10). Next bid is capped at headroom 5 -> fills +5 (q=+15 = q_max).
    # 3rd sell print hits bid: we must NOT fill (increasing side pulled).
    # Then a buy print hits our ask: -10 (q=+5), freeing 10 headroom -> bid re-enables and fills.
    books = _books([
        (T0, 0.50, 0, 0.51, 0),
        (T0 + 5000, 0.50, 0, 0.51, 0),
    ])
    fills = _fills([
        (T0 + 500, 0.50, 20, False),   # fills +10 (q=10)
        (T0 + 1000, 0.50, 20, False),  # fills +5 (q=15, hits cap!)
        (T0 + 1500, 0.50, 20, False),  # must be ignored (bid pulled at q=15)
        (T0 + 2000, 0.51, 20, True),   # ask fills -10 (q=5, headroom now 10)
        (T0 + 2500, 0.50, 20, False),  # bid re-enabled -> fills +10 (q=15)
        (T0 + 3000, 0.50, 20, False),  # blocked again at q=15
    ])
    sp = SimParams(size=10.0, latency_ms=100)
    out = simulate_window_capped(books, fills, WS, WS + 300, sp, q_max=15.0)
    assert [(f.maker_buys_up, f.qty) for f in out] == [
        (True, 10.0),
        (True, 5.0),
        (False, 10.0),
        (True, 10.0),
    ]
    assert peak_abs_inventory(out) == pytest.approx(15.0)

    with pytest.raises(ValueError, match="q_max"):
        simulate_window_capped(books, fills, WS, WS + 300, sp, q_max=0.0)


def test_latency_and_size_monotonicity_on_synthetic_book():
    # Touch moves every 400 ms; trades occur 200 ms after each book update behind queue 10.
    # At 50 ms & 150 ms latency, we rest before each trade and capture volume.
    # At 250 ms & 500 ms latency, our order is still pending when the trade hits -> 0 fills.
    book_rows = []
    fill_rows = []
    for k in range(5):
        t_b = T0 + k * 1000
        bb = 0.48 + 0.01 * (k % 2)
        ba = bb + 0.01
        book_rows.append((t_b, bb, 10.0, ba, 10.0))
        # Trade of size 35 eats queue 10, leaving 25 available for our maker order
        fill_rows.append((t_b + 200, bb, 35.0, False))
        fill_rows.append((t_b + 200, ba, 35.0, True))
    books = _books(book_rows)
    fills = _fills(fill_rows)
    markets = pl.DataFrame({"slug": ["w1"], "window_start": [WS], "window_end": [WS + 300],
                            "up_won": [True]})

    rows = run_e3_sweep(
        books, fills, markets,
        latencies_ms=(50, 150, 250, 500),
        sizes=(1.0, 10.0, 50.0),
        q_caps=(None,),
        reps=50,
        seed=7,
    )
    by_key = {(r.latency_ms, r.size): r.attribution.total_contracts for r in rows}

    # Latency monotonicity: higher latency <= lower latency fills at every size
    for sz in (1.0, 10.0, 50.0):
        assert by_key[(50, sz)] >= by_key[(150, sz)] >= by_key[(250, sz)] >= by_key[(500, sz)]
        assert by_key[(50, sz)] > 0
        assert by_key[(250, sz)] == 0.0

    # Size monotonicity at active latency (50 ms):
    # Each trade leaves 25 contracts after queue 10; 10 trades total (5 bid + 5 ask):
    # size=1 -> 10, size=10 -> 100, size=50 -> 250 (partial fills of 25 each)
    assert by_key[(50, 1.0)] == pytest.approx(10.0)
    assert by_key[(50, 10.0)] == pytest.approx(100.0)
    assert by_key[(50, 50.0)] == pytest.approx(250.0)


# ---- 3. E2 side-mode bias comparator & error-P&L correlation ------------------------------


def _params() -> CensusParams:
    return CensusParams(
        moneyness_edges=(0.0, 0.10, 0.20, 0.30, 0.40),
        hour_block_h=6,
        bootstrap_reps=200,
        bootstrap_seed=123,
        top_wallets=10,
        target_max_abs_moneyness=0.30,
        target_min_seconds_left=15,
        stop_point_below_c=0.3,
        stop_lower_at_or_below_c=0.0,
        go_point_at_least_c=0.5,
        go_lower_at_least_c=0.2,
    )


def test_compare_side_modes_detects_upward_tick_bias_on_toxic_misclassification():
    # Two windows (Up wins in both, pay = 1.0):
    # In each window:
    #   t=10s: price 0.50 (initial)
    #   t=20s: price 0.49, true taker SELLS Up (maker BUYS @ 0.49 -> +51c); tick=False (OK)
    #   t=30s: price 0.49, true taker BUYS Up (maker SELLS @ 0.49 -> -51c); zero-tick carries False!
    #          Tick rule misclassifies this losing maker fill -> flips -51c to +51c (UPWARD bias).
    #   t=40s: price 0.52 (for 5s/30s markout visibility)
    prod = Product("btc-5m", "btc", "btc-updown-5m", 300, (0, 60, 120, 180, 240, 270, 300))
    w1, w2 = WS, WS + 300
    markets = pl.DataFrame(
        {
            "slug": ["w1", "w2"],
            "window_start": [w1, w2],
            "window_end": [w1 + 300, w2 + 300],
            "up_won": [True, True],
        }
    )

    tns_rows = []
    print_rows = []
    book_rows = []
    seq = 0
    for slug, ws in (("w1", w1), ("w2", w2)):
        # Books just before each fill (100 ms earlier)
        book_rows.extend([
            {"slug": slug, "server_ms": (ws + 10) * 1000 - 100, "best_bid": 0.49, "best_ask": 0.50},
            {"slug": slug, "server_ms": (ws + 20) * 1000 - 100, "best_bid": 0.49, "best_ask": 0.50},
            {"slug": slug, "server_ms": (ws + 30) * 1000 - 100, "best_bid": 0.48, "best_ask": 0.49},
            {"slug": slug, "server_ms": (ws + 40) * 1000 - 100, "best_bid": 0.51, "best_ask": 0.52},
        ])
        events = [
            (ws + 10, 0.50, 10.0, True),   # tick=None (first fill), quote=True
            (ws + 20, 0.49, 10.0, False),  # tick=False (correct), quote=False, maker wins +51c
            (ws + 30, 0.49, 10.0, True),   # tick=False (WRONG!), quote=True, maker loses -51c
            (ws + 40, 0.52, 10.0, True),   # tick=True (correct), quote=True, maker loses -48c
        ]
        for t_s, px, q, taker_buy in events:
            tns_rows.append(
                {"ts_ns": t_s * S, "slug": slug, "price": px, "qty": q, "seq": seq}
            )
            print_rows.append(
                {
                    "slug": slug,
                    "trade_ms": t_s * 1000,
                    "trade_ns": t_s * S,
                    "price": px,
                    "qty": q,
                    "taker_buys_up": taker_buy,
                    "maker_action": "ORDER_ACTION_BUY",
                    "taker_action": "ORDER_ACTION_BUY",
                }
            )
            seq += 1

    sided = infer_sides(pl.DataFrame(tns_rows), pl.DataFrame(print_rows), pl.DataFrame(book_rows))
    res = compare_side_modes(sided, markets, prod, _params(), horizons=(5, 30), reps=100, seed=7)

    # All 3 fills per window with non-null tick have fresh books and stream sides
    sc = res["stream_and_quote"]
    assert sc.fills == 6
    assert sc.quote_covered_share == pytest.approx(1.0)

    # True settlement P&L per window on the 3 fills:
    # +5.10 (buy@0.49) - 5.10 (sell@0.49) - 4.80 (sell@0.52) = -4.80 / 30 = -16c
    assert sc.modes["stream_exact"].settlement.edge_c == pytest.approx(-16.0)
    # Quote rule is 100% accurate here -> matches stream_exact exactly
    assert sc.modes["quote_only"].settlement.edge_c == pytest.approx(-16.0)
    # Tick rule flips the -5.10 losing fill to +5.10 -> (+5.10 + 5.10 - 4.80) / 30 = +18c!
    assert sc.modes["tick_only"].settlement.edge_c == pytest.approx(+18.0)

    # Paired bias: tick_only - stream_exact = +34.0c (upward bias!)
    bias_map = {(b.candidate, b.reference): b for b in sc.biases}
    assert bias_map[("tick_only", "stream_exact")].settlement_bias.edge_c == pytest.approx(+34.0)
    assert bias_map[("quote_only", "stream_exact")].settlement_bias.edge_c == pytest.approx(0.0)

    # Check exact algebraic error-correlation identity:
    # err_rate = 1/3; ref_edge_wrong = -51c; ref_edge_correct = (+51 - 48)/2 = +1.5c
    # bias = -2 * (1/3) * (-51) = +34c; wrong - correct = -52.5c (negative correlation!)
    ec = next(
        c
        for c in sc.error_correlations
        if c.candidate == "tick_only"
        and c.reference == "stream_exact"
        and c.horizon == "settlement"
    )
    assert ec.error_rate_contracts == pytest.approx(1.0 / 3.0)
    assert ec.ref_edge_wrong.edge_c == pytest.approx(-51.0)
    assert ec.ref_edge_correct.edge_c == pytest.approx(+1.5)
    assert ec.wrong_minus_correct_c == pytest.approx(-52.5)
    assert ec.weighted_corr < 0
    assert ec.excess_over_naive_c == pytest.approx(
        -2.0 * ec.error_rate_contracts * (1.0 - ec.error_rate_contracts) * ec.wrong_minus_correct_c
    )
