"""Unit tests for the Phase 3 event-driven backtester (`backtest/sim.py`)."""

from __future__ import annotations

import math

import polars as pl
import pytest

from backtest import sim as sim_mod
from backtest.sim import (
    BacktestConfig,
    LatencyModel,
    SimIndexFeed,
    simulate_window,
    summarize_backtest,
)
from ledger.fees import us_taker_fee
from strategy.live.params import LiveParams
from strategy.live.risk import Risk


def _books_df(rows: list[dict]) -> pl.DataFrame:
    schema = {
        "server_ms": pl.Int64,
        "recv_ms": pl.Int64,
        "state": pl.String,
        "best_bid": pl.Float64,
        "best_ask": pl.Float64,
        "bid_px": pl.List(pl.Float64),
        "bid_sz": pl.List(pl.Float64),
        "ask_px": pl.List(pl.Float64),
        "ask_sz": pl.List(pl.Float64),
    }
    full = []
    for r in rows:
        bb = r["best_bid"]
        ba = r["best_ask"]
        full.append(
            {
                "server_ms": int(r["server_ms"]),
                "recv_ms": int(r.get("recv_ms", r["server_ms"])),
                "state": str(r.get("state", "MARKET_STATE_OPEN")),
                "best_bid": bb,
                "best_ask": ba,
                "bid_px": r.get("bid_px", [bb] if bb is not None else []),
                "bid_sz": r.get("bid_sz", [10.0] if bb is not None else []),
                "ask_px": r.get("ask_px", [ba] if ba is not None else []),
                "ask_sz": r.get("ask_sz", [10.0] if ba is not None else []),
            }
        )
    return pl.DataFrame(full, schema=schema)


def _fills_df(rows: list[tuple[int, float, float, bool]]) -> pl.DataFrame:
    return pl.DataFrame(
        [
            {"ts_ns": int(t_ms) * 1_000_000, "price": float(px), "qty": float(qty),
             "taker_buys_up": bool(tbu)}
            for t_ms, px, qty, tbu in rows
        ],
        schema={
            "ts_ns": pl.Int64,
            "price": pl.Float64,
            "qty": pl.Float64,
            "taker_buys_up": pl.Boolean,
        },
    )


def _flat_prints(start: int, end: int, level: float = 50_000.0, wobble: float = 2.0
                 ) -> dict[int, float]:
    """Warmup + window 1-second index prints with small non-zero vol so sigma warms up."""
    out: dict[int, float] = {}
    for s in range(start - 600, end + 5):
        out[s] = level + wobble * math.sin(s * 0.3)
    return out


# ---- 1. In-flight cancel race ------------------------------------------------------------


def test_inflight_cancel_race_before_and_after_ack() -> None:
    """Fill before `t_cancel + cancel_latency_ms` hits (`in_cancel_race=True`);
    fill at or after `t_cancel + cancel_latency_ms` misses cleanly."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    # Quote rests at bid=0.50 (queue_ahead=0 after 100ms order arrival at t0+1100).
    # At t0+2000 book shifts to 0.55/0.56 -> naive touch decides to cancel 0.50 bid at t0+2000.
    # With cancel_latency_ms=100, cancel acks at t0+2100.
    books = _books_df([
        {"server_ms": t0 + 1000, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [0.0], "ask_px": [0.51], "ask_sz": [100.0]},
        {"server_ms": t0 + 2000, "best_bid": 0.55, "best_ask": 0.56,
         "bid_px": [0.55], "bid_sz": [10.0], "ask_px": [0.56], "ask_sz": [10.0]},
    ])
    cfg = BacktestConfig(
        params=LiveParams(size=5.0, q_max=50.0),
        latency=LatencyModel(order_latency_ms=100, cancel_latency_ms=100,
                             use_recorded_recv_ms=False),
        strategy_mode="naive_touch",
        naive_instant_cancel=False,
    )

    # Case A: taker sell at 0.50 arrives at t0+2050 (< t0+2100) -> MUST hit in cancel race!
    res_hit = simulate_window(
        books, _fills_df([(t0 + 2050, 0.50, 5.0, False)]),
        window_start=ws, window_end=we, k=50_000.0, up_won=False, config=cfg,
    )
    assert len(res_hit.fills) == 1
    assert res_hit.fills[0].maker_buys_up is True
    assert res_hit.fills[0].price == pytest.approx(0.50)
    assert res_hit.fills[0].qty == pytest.approx(5.0)
    assert res_hit.fills[0].in_cancel_race is True
    assert res_hit.cancel_race_fills == 1
    assert res_hit.cancel_race_contracts == pytest.approx(5.0)

    # Case B: taker sell at 0.50 arrives at t0+2100 (== t_cancel + cancel_latency_ms) -> MISSES!
    res_miss = simulate_window(
        books, _fills_df([(t0 + 2100, 0.50, 5.0, False)]),
        window_start=ws, window_end=we, k=50_000.0, up_won=False, config=cfg,
    )
    assert len(res_miss.fills) == 0
    assert res_miss.cancel_race_fills == 0


# ---- 2. Post-only rejection on arrival ---------------------------------------------------


def test_post_only_rejected_if_touch_crosses_during_order_latency() -> None:
    """If the opposite touch moves across our price during `order_latency_ms`,
    the post-only order is rejected at arrival and receives zero fills."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    # At t0+1000 strategy sees 0.50/0.51 and decides to place bid=0.50, ask=0.51.
    # Order arrives at t0+1150 (order_latency_ms=150).
    # At t0+1050 (BEFORE arrival), true venue book drops to 0.48/0.49 -> bid 0.50 >= ask 0.49!
    books = _books_df([
        {"server_ms": t0 + 1000, "recv_ms": t0 + 1000, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [0.0], "ask_px": [0.51], "ask_sz": [100.0]},
        {"server_ms": t0 + 1050, "recv_ms": t0 + 1300, "best_bid": 0.48, "best_ask": 0.49,
         "bid_px": [0.48], "bid_sz": [10.0], "ask_px": [0.49], "ask_sz": [10.0]},
    ])
    # Taker sells through 0.48 at t0+1200 (after arrival): if bid 0.50 had been accepted it
    # would have filled! Because post-only rejected it, 0 fills occur.
    fills = _fills_df([(t0 + 1200, 0.48, 20.0, False)])
    cfg = BacktestConfig(
        params=LiveParams(size=5.0, q_max=50.0),
        latency=LatencyModel(order_latency_ms=150, cancel_latency_ms=150,
                             use_recorded_recv_ms=True),
        strategy_mode="naive_touch",
    )
    res = simulate_window(
        books, fills, window_start=ws, window_end=we, k=50_000.0, up_won=False, config=cfg
    )
    assert res.post_only_rejects >= 1
    assert len(res.fills) == 0


# ---- 3. Queue depletion, conservative shrinkage, and trade-through -----------------------


def test_queue_depletion_shrinkage_and_trade_through() -> None:
    """Queue ahead must be depleted first at our price; displayed shrinkage reduces queue;
    trade-through fills remaining leaves in full."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    books = _books_df([
        # At t0+1000 bid=0.50 has 20 ahead of us; order (size 10) rests at t0+1050.
        {"server_ms": t0 + 1000, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [20.0], "ask_px": [0.51], "ask_sz": [100.0]},
        # At t0+1200 displayed size at 0.50 grows to 40 -> queue MUST stay 20 (conservative).
        {"server_ms": t0 + 1200, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [40.0], "ask_px": [0.51], "ask_sz": [100.0]},
        # At t0+1400 displayed size drops to 12 -> queue shrinks to 12.
        {"server_ms": t0 + 1400, "best_bid": 0.50, "best_ask": 0.51,
         "bid_px": [0.50], "bid_sz": [12.0], "ask_px": [0.51], "ask_sz": [100.0]},
    ])
    fills = _fills_df([
        # t0+1300: sell 10 at 0.50 -> queue 20 -> 10 (no fill yet)
        (t0 + 1300, 0.50, 10.0, False),
        # t0+1500: displayed shrunk to 12, but queue was already 10 (<12), so queue stays 10!
        # Sell 13 at 0.50 -> depletes remaining 10 ahead, fills 3 of our 10 leaves!
        (t0 + 1500, 0.50, 13.0, False),
        # t0+1600: sell 1 at 0.49 (trade-through!). Audit #24: a 1-contract print can fill at
        # most 1 contract, not our 7 leaves (the old sim filled all 7).
        (t0 + 1600, 0.49, 1.0, False),
    ])
    cfg = BacktestConfig(
        params=LiveParams(size=10.0, q_max=50.0),
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        strategy_mode="naive_touch",
    )
    res = simulate_window(
        books, fills, window_start=ws, window_end=we, k=50_000.0, up_won=True, config=cfg
    )
    assert len(res.fills) == 2
    assert res.fills[0].qty == pytest.approx(3.0)
    assert res.fills[0].price == pytest.approx(0.50)
    assert res.fills[0].trade_through is False
    assert res.fills[1].qty == pytest.approx(1.0)
    assert res.fills[1].price == pytest.approx(0.50)
    assert res.fills[1].trade_through is True


# ---- 4. Exact P&L identity & US banker's-rounded taker exit fee --------------------------


def test_pnl_accounting_identity_and_us_bankers_rounded_exit_fee() -> None:
    """Verify `round_trip_pnl + leftover_pnl - exit_fees == net_settlement_pnl`
    and exact `ledger.fees.us_taker_fee` banker's rounding on aggressive taker exits."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    k = 50_000.0
    # Index modestly above K (+2 bp -> p_model ~ 0.64), so when book jumps to 0.80/0.81
    # with model_weight=0.5, p_fair (~0.73) is well below best_bid - fee -> taker exit!
    prints = _flat_prints(ws, we, level=50_010.0, wobble=1.5)
    # Build dense causal spot ticks matching prints so s_e < 0.5 bp (nowcast_ok=True)
    spot = [
        (s * 1000 + k_ms, prints[s])
        for s in range(ws - 120, we + 1)
        for k_ms in (0, 200, 400, 600, 800)
    ]

    books = _books_df([
        {"server_ms": t0 + 10_000, "best_bid": 0.72, "best_ask": 0.74,
         "bid_px": [0.72], "bid_sz": [0.0], "ask_px": [0.74], "ask_sz": [50.0]},
        {"server_ms": t0 + 10_300, "best_bid": 0.72, "best_ask": 0.74,
         "bid_px": [0.72], "bid_sz": [0.0], "ask_px": [0.74], "ask_sz": [50.0]},
        # Book jumps to 0.80/0.81 while index stays at 50_010 (p_model ~ 0.64):
        # With model_weight=0.5, p_fair < 0.80 - fee -> aggressive taker exit at 0.80!
        {"server_ms": t0 + 11_000, "best_bid": 0.80, "best_ask": 0.81,
         "bid_px": [0.80], "bid_sz": [50.0], "ask_px": [0.81], "ask_sz": [50.0]},
        {"server_ms": t0 + 11_500, "best_bid": 0.80, "best_ask": 0.81,
         "bid_px": [0.80], "bid_sz": [50.0], "ask_px": [0.81], "ask_sz": [50.0]},
    ])
    # Passive bid gets swept at t0+10_500
    fills = _fills_df([
        (t0 + 10_500, 0.50, 5.0, False),  # sweeps our resting bid
    ])
    p = LiveParams(
        size=5.0,
        q_max=10.0,
        d_max_usd_per_bp=10.0,
        v_max_usd=50.0,
        l_w_usd=50.0,
        model_weight=0.5,
        min_abs_moneyness=0.10,
        max_abs_moneyness=0.45,
        api_taker_theta=0.0695,
        taker_rebate=0.70,
        spot_stale_s=1.0,
        spot_stale_late_s=1.0,
        book_stale_s=5.0,
    )
    cfg = BacktestConfig(
        params=p,
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        use_exit_manager=True,
        use_risk_manager=False,
        fixed_s_e_bp=0.2,
    )
    res = simulate_window(
        books, fills, window_start=ws, window_end=we, k=k, up_won=True,
        index_prints=prints, spot_updates=spot, config=cfg,
    )

    exit_fills = [f for f in res.fills if f.is_exit]
    assert len(exit_fills) >= 1, "expected aggressive taker exit to trigger"

    # Verify exact US banker's-rounded fee net of rebate on every exit fill
    for ef in exit_fills:
        expected_gross = float(
            us_taker_fee(f"{p.api_taker_theta}", f"{ef.qty:.6f}", f"{ef.price:.2f}")
        )
        expected_net = expected_gross * (1.0 - p.taker_rebate)
        assert ef.fee_usd == pytest.approx(expected_net, abs=1e-12)

    # Verify exact Section 4.1 accounting identity
    identity_lhs = res.attribution.round_trip_pnl + res.attribution.leftover_pnl - res.exit_fees_usd
    assert identity_lhs == pytest.approx(res.net_settlement_pnl, abs=1e-12)
    summary = summarize_backtest([res], reps=100, seed=42)
    assert summary.max_identity_error < 1e-12
    assert summary.exit_volume_share > 0.0
    assert summary.exit_fees_usd == pytest.approx(res.exit_fees_usd, abs=1e-12)


# ---- 5. Spot-driven cancel-first beats adverse sweep -------------------------------------


def test_spot_cancel_first_avoids_adverse_sweep_when_faster_than_venue_lag() -> None:
    """When Coinbase spot drops 100 ms before the venue sweep hits, spot-driven cancel-first
    at `cancel_latency_ms=50` cancels BEFORE the sweep (0 adverse fills), whereas:
      - `cancel_latency_ms=150` loses the cancel race (`in_cancel_race=True`), and
      - `spot_cancel_first=False` (pure venue-mid) gets hit even at `cancel_latency_ms=50`."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    k = 50_000.0
    # Warm up index near 50_020 (slightly above K -> Up ~ 0.72, inside [0.20, 0.40])
    prints = _flat_prints(ws, we, level=50_020.0, wobble=0.5)

    # Spot is flat at 50_020 until t0 + 10_500, when BTC suddenly drops -120 USD (-24 bp)!
    spot: list[tuple[int, float]] = []
    for s in range(ws - 120, ws + 10):
        for off in (0, 250, 500, 750):
            spot.append((s * 1000 + off, prints[s]))
    spot.append((t0 + 10_000, 50_020.0))
    spot.append((t0 + 10_250, 50_020.0))
    spot.append((t0 + 10_500, 49_900.0))  # sharp -24 bp BTC crash!
    spot.append((t0 + 10_750, 49_900.0))

    # Venue book stays STALE at 0.74/0.76 until t0 + 10_700; toxic taker sweeps at t0 + 10_600
    # (100 ms AFTER the spot crash at t0 + 10_500, and 100 ms BEFORE the venue book updates).
    books = _books_df([
        {"server_ms": t0 + 10_000, "best_bid": 0.74, "best_ask": 0.76,
         "bid_px": [0.74], "bid_sz": [0.0], "ask_px": [0.76], "ask_sz": [100.0]},
        {"server_ms": t0 + 10_700, "best_bid": 0.40, "best_ask": 0.42,
         "bid_px": [0.40], "bid_sz": [10.0], "ask_px": [0.42], "ask_sz": [10.0]},
    ])
    fills = _fills_df([
        (t0 + 10_600, 0.50, 20.0, False),  # toxic sell sweep through all bids down to 0.50
    ])

    base_params = LiveParams(
        size=10.0,
        q_max=50.0,
        d_max_usd_per_bp=10.0,
        v_max_usd=50.0,
        l_w_usd=50.0,
        model_weight=0.0,
        min_abs_moneyness=0.20,
        max_abs_moneyness=0.40,
        spot_stale_s=1.0,
        spot_stale_late_s=1.0,
        book_stale_s=5.0,
        spot_shock_sigma=100.0,  # isolate theta*h cancel-first (not just 4-sigma shock)
    )

    # A) spot_cancel_first=True, cancel_latency_ms=50 (< 100 ms spot lead) -> AVOIDED!
    res_fast = simulate_window(
        books, fills, window_start=ws, window_end=we, k=k, up_won=False,
        index_prints=prints, spot_updates=spot,
        config=BacktestConfig(
            params=base_params,
            latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                                 use_recorded_recv_ms=False),
            spot_cancel_first=True,
            use_risk_manager=False,
            use_exit_manager=False,
            fixed_s_e_bp=0.2,
        ),
    )
    assert res_fast.orders_placed >= 1
    assert res_fast.cancels_sent >= 1
    assert len(res_fast.fills) == 0, "spot cancel-first (50ms) should beat 100ms sweep"

    # B) spot_cancel_first=True, cancel_latency_ms=150 (> 100 ms spot lead) -> CANCEL-RACE HIT!
    res_slow = simulate_window(
        books, fills, window_start=ws, window_end=we, k=k, up_won=False,
        index_prints=prints, spot_updates=spot,
        config=BacktestConfig(
            params=base_params,
            latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=150,
                                 use_recorded_recv_ms=False),
            spot_cancel_first=True,
            use_risk_manager=False,
            use_exit_manager=False,
            fixed_s_e_bp=0.2,
        ),
    )
    assert len(res_slow.fills) == 1
    assert res_slow.fills[0].in_cancel_race is True

    # C) spot_cancel_first=False (pure venue-mid) -> HIT even at 50 ms cancel latency!
    res_nospot = simulate_window(
        books, fills, window_start=ws, window_end=we, k=k, up_won=False,
        index_prints=prints, spot_updates=spot,
        config=BacktestConfig(
            params=base_params,
            latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                                 use_recorded_recv_ms=False),
            spot_cancel_first=False,
            use_risk_manager=False,
            use_exit_manager=False,
            fixed_s_e_bp=0.2,
        ),
    )
    assert len(res_nospot.fills) == 1
    assert res_nospot.fills[0].in_cancel_race is False


# ---- 6. Zero lookahead / strict causal invariance ----------------------------------------


def test_zero_lookahead_future_perturbation_invariance() -> None:
    """Mutating future books, future fills, future prints, and future spot ticks strictly
    after `t_cut` must produce identical fills and decisions on `[window_start, t_cut]`."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    t_cut = t0 + 30_000
    k = 50_000.0

    prints_a = _flat_prints(ws, we, level=50_025.0, wobble=1.0)
    prints_b = dict(prints_a)
    for s in range(ws + 31, we + 5):
        prints_b[s] = 48_000.0  # violent crash strictly after t_cut

    spot_a = [
        (s * 1000 + off, prints_a[s])
        for s in range(ws - 120, we + 1)
        for off in (0, 300, 600)
    ]
    spot_b = [(t, v if t <= t_cut else 48_000.0) for t, v in spot_a]

    books_a = _books_df([
        {"server_ms": t0 + 10_000, "best_bid": 0.74, "best_ask": 0.76,
         "bid_px": [0.74], "bid_sz": [0.0], "ask_px": [0.76], "ask_sz": [0.0]},
        {"server_ms": t0 + 20_000, "best_bid": 0.75, "best_ask": 0.77,
         "bid_px": [0.75], "bid_sz": [0.0], "ask_px": [0.77], "ask_sz": [0.0]},
        {"server_ms": t0 + 40_000, "best_bid": 0.76, "best_ask": 0.78,
         "bid_px": [0.76], "bid_sz": [0.0], "ask_px": [0.78], "ask_sz": [0.0]},
    ])
    books_b = _books_df([
        {"server_ms": t0 + 10_000, "best_bid": 0.74, "best_ask": 0.76,
         "bid_px": [0.74], "bid_sz": [0.0], "ask_px": [0.76], "ask_sz": [0.0]},
        {"server_ms": t0 + 20_000, "best_bid": 0.75, "best_ask": 0.77,
         "bid_px": [0.75], "bid_sz": [0.0], "ask_px": [0.77], "ask_sz": [0.0]},
        {"server_ms": t0 + 40_000, "best_bid": 0.15, "best_ask": 0.17,
         "bid_px": [0.15], "bid_sz": [0.0], "ask_px": [0.17], "ask_sz": [0.0]},
    ])
    fills_a = _fills_df([
        (t0 + 15_000, 0.70, 5.0, False),
        (t0 + 25_000, 0.80, 5.0, True),
        (t0 + 45_000, 0.70, 5.0, False),
    ])
    fills_b = _fills_df([
        (t0 + 15_000, 0.70, 5.0, False),
        (t0 + 25_000, 0.80, 5.0, True),
        (t0 + 45_000, 0.10, 50.0, False),
    ])
    cfg = BacktestConfig(
        params=LiveParams(size=5.0, q_max=50.0, model_weight=0.5, book_stale_s=15.0,
                          spot_stale_s=1.0, spot_stale_late_s=1.0),
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        fixed_s_e_bp=0.2,
    )

    res_a = simulate_window(
        books_a, fills_a, window_start=ws, window_end=we, k=k, up_won=True,
        index_prints=prints_a, spot_updates=spot_a, config=cfg,
    )
    res_b = simulate_window(
        books_b, fills_b, window_start=ws, window_end=we, k=k, up_won=False,
        index_prints=prints_b, spot_updates=spot_b, config=cfg,
    )
    early_a = [f for f in res_a.fills if f.ts_ns <= t_cut * 1_000_000]
    early_b = [f for f in res_b.fills if f.ts_ns <= t_cut * 1_000_000]
    assert len(early_a) >= 1
    assert early_a == early_b


def test_sim_index_feed_causal_sigma_and_residuals() -> None:
    """SimIndexFeed computes EWMA sigma and residuals identically to live IndexFeed."""
    feed = SimIndexFeed(ret_s=5, halflife_s=300.0)
    prints = _flat_prints(1000, 1100, level=50_000.0, wobble=5.0)
    spot = [(s * 1000, prints[s] + 0.5) for s in range(900, 1000)]
    feed.warmup(lambda s: prints.get(s), 900, 999, spot)
    assert feed.n_ret >= 90
    assert feed.last_print_t == 999
    assert feed.print_at(1000) is None  # strictly causal: future print not visible
    assert feed.s_e_bp() is not None
    sig = feed.sigma(0.3, 5.0)
    assert 0.3e-4 <= sig <= 5.0e-4


def test_bankers_rounding_half_cent_taker_fee() -> None:
    """Verify `_taker_fee_net` uses exact `ROUND_HALF_EVEN` (banker's rounding) via ledger.fees."""
    from backtest.sim import _taker_fee_net

    # Exact half-cent boundaries at p=0.50 -> p(1-p)=0.25:
    # theta=0.06, qty=1 -> exact $0.015 -> rounds half-even to $0.02
    assert _taker_fee_net(0.06, 0.0, 1.0, 0.50) == pytest.approx(0.02, abs=1e-12)
    # theta=0.10, qty=1 -> exact $0.025 -> rounds half-even to $0.02 (NOT $0.03!)
    assert _taker_fee_net(0.10, 0.0, 1.0, 0.50) == pytest.approx(0.02, abs=1e-12)
    # theta=0.14, qty=1 -> exact $0.035 -> rounds half-even to $0.04
    assert _taker_fee_net(0.14, 0.0, 1.0, 0.50) == pytest.approx(0.04, abs=1e-12)
    # Plan Appendix B worked example: API theta=0.0695, 5 contracts at 50c -> exact 8.69c -> 9c
    assert _taker_fee_net(0.0695, 0.0, 5.0, 0.50) == pytest.approx(0.09, abs=1e-12)
    # With 70% API taker rebate: 9c * 0.30 = 2.7c
    assert _taker_fee_net(0.0695, 0.70, 5.0, 0.50) == pytest.approx(0.027, abs=1e-12)


def test_multiwindow_summary_identity_and_uptime_shares() -> None:
    """Multi-window aggregation preserves exact P&L identity and uptime accounting."""
    ws1, we1 = 1_000_000, 1_000_300
    ws2, we2 = 1_000_300, 1_000_600
    cfg = BacktestConfig(
        params=LiveParams(size=10.0, q_max=20.0),
        latency=LatencyModel(order_latency_ms=50, cancel_latency_ms=50,
                             use_recorded_recv_ms=False),
        strategy_mode="naive_touch",
    )
    results = []
    for ws, we, won in ((ws1, we1, True), (ws2, we2, False)):
        t0 = ws * 1000
        bk = _books_df([
            {"server_ms": t0 + 1000, "best_bid": 0.49, "best_ask": 0.51,
             "bid_px": [0.49], "bid_sz": [0.0], "ask_px": [0.51], "ask_sz": [0.0]},
            {"server_ms": t0 + 10_000, "best_bid": 0.49, "best_ask": 0.51,
             "bid_px": [0.49], "bid_sz": [0.0], "ask_px": [0.51], "ask_sz": [0.0]},
        ])
        fl = _fills_df([
            (t0 + 2000, 0.49, 10.0, False),  # maker buys 10 at 0.49
            (t0 + 4000, 0.51, 10.0, True),   # maker sells 10 at 0.51 (+2c/pair RT!)
            (t0 + 6000, 0.49, 10.0, False),  # leftover long 10 at 0.49
        ])
        results.append(
            simulate_window(bk, fl, window_start=ws, window_end=we, k=50_000.0,
                            up_won=won, config=cfg)
        )

    summary = summarize_backtest(results, reps=200, seed=123)
    assert summary.windows == 2
    assert summary.max_identity_error < 1e-12
    assert summary.peak_abs_q <= 20.0 + 1e-9
    assert summary.round_trip_capture_per_pair.edge_c == pytest.approx(2.0, abs=1e-9)
    # Reason shares must partition 100% of window time
    assert sum(summary.reason_time_share.values()) == pytest.approx(1.0, abs=1e-6)



# ---- 7. Live rules as app.py calls them (post-only flag, exit guards, resting sizes) -------


def _plan_params(**overrides) -> LiveParams:
    base = dict(
        size=5.0,
        q_max=50.0,
        d_max_usd_per_bp=10.0,
        v_max_usd=50.0,
        l_w_usd=50.0,
        model_weight=0.0,
        min_abs_moneyness=0.20,
        max_abs_moneyness=0.40,
        spot_stale_s=1.0,
        spot_stale_late_s=1.0,
        book_stale_s=5.0,
        spot_shock_sigma=100.0,
    )
    base.update(overrides)
    return LiveParams(**base)


def _plan_cfg(params: LiveParams, *, order_ms: int = 150, cancel_ms: int = 150,
              recorded_recv: bool = False, use_exit_manager: bool = False) -> BacktestConfig:
    return BacktestConfig(
        params=params,
        latency=LatencyModel(order_latency_ms=order_ms, cancel_latency_ms=cancel_ms,
                             use_recorded_recv_ms=recorded_recv),
        spot_cancel_first=True,
        use_exit_manager=use_exit_manager,
        fixed_s_e_bp=0.2,
    )


def _plan_spot(ws: int, last_s: int) -> tuple[dict[int, float], list[tuple[int, float]]]:
    """Flat index prints and Coinbase-like spot ticks every 250 ms up to `last_s` seconds."""
    prints = _flat_prints(ws, ws + 10, level=50_020.0, wobble=0.5)
    spot = [(s * 1000 + off, prints[s]) for s in range(ws - 120, ws + last_s + 1)
            for off in (0, 250, 500, 750)]
    return prints, sorted(spot)


def test_post_only_cross_is_reported_as_postonly_not_error() -> None:
    """A post-only bid that the venue ask passes during order latency is a routine post-only
    reject: `Risk.on_order(postonly=True)`, counted apart from genuine errors."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    prints, spot = _plan_spot(ws, last_s=10)
    # Quotes rest near 0.80 after the first book; the second book's ask (0.76) passes them
    # before the orders arrive at +150 ms.
    books = _books_df([
        {"server_ms": t0 + 3000, "best_bid": 0.80, "best_ask": 0.82},
        {"server_ms": t0 + 3040, "best_bid": 0.74, "best_ask": 0.76},
    ])
    params = _plan_params()
    risk = Risk(params)
    res = simulate_window(
        books, _fills_df([]), window_start=ws, window_end=we, k=50_000.0, up_won=False,
        index_prints=prints, spot_updates=spot, config=_plan_cfg(params), risk=risk,
    )
    assert res.post_only_rejects == 1
    counts = risk.order_counts(float(ws + 10))
    assert counts["postonly"] == res.post_only_rejects
    assert counts["error"] == 0
    assert counts["ok"] == res.orders_placed - res.post_only_rejects


def test_closed_market_refusal_is_a_genuine_error_not_postonly() -> None:
    """ASSUMPTION (backtest/sim.py): an order that reaches a venue no longer open is refused
    for a reason that is not a crossing, so it counts toward the error breaker."""
    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    prints, spot = _plan_spot(ws, last_s=10)
    # The venue closes at +3100 ms, but the strategy only sees that frame at +3500 ms, so the
    # orders it placed at +3000 ms arrive at +3150 ms into a closed market.
    books = _books_df([
        {"server_ms": t0 + 3000, "recv_ms": t0 + 3000, "best_bid": 0.80, "best_ask": 0.82},
        {"server_ms": t0 + 3100, "recv_ms": t0 + 3500, "best_bid": 0.80, "best_ask": 0.82,
         "state": "MARKET_STATE_CLOSED"},
    ])
    params = _plan_params()
    risk = Risk(params)
    res = simulate_window(
        books, _fills_df([]), window_start=ws, window_end=we, k=50_000.0, up_won=False,
        index_prints=prints, spot_updates=spot,
        config=_plan_cfg(params, recorded_recv=True), risk=risk,
    )
    assert res.orders_placed >= 1
    assert res.post_only_rejects == 0
    counts = risk.order_counts(float(ws + 10))
    assert counts["error"] == res.orders_placed
    assert counts["postonly"] == 0


def test_live_rule_arguments_come_from_the_params_object(monkeypatch) -> None:
    """The sim passes the `[live]` exit guards and the resting sizes to the production
    functions, and the book age is measured against the nowcast time the fair value uses."""
    calls_exit: list[dict] = []
    calls_block: list[dict] = []
    orig_exit = sim_mod.exit_decision
    orig_block = Risk.blocked_sides

    def spy_exit(*args, **kwargs):
        calls_exit.append(kwargs)
        return orig_exit(*args, **kwargs)

    def spy_block(self, *args, **kwargs):
        calls_block.append(kwargs)
        return orig_block(self, *args, **kwargs)

    monkeypatch.setattr(sim_mod, "exit_decision", spy_exit)
    monkeypatch.setattr(Risk, "blocked_sides", spy_block)

    ws, we = 1_000_000, 1_000_300
    t0 = ws * 1000
    # Spot stops at +3.75 s while the venue book is refreshed at +3.04 s and the index keeps
    # printing: the nowcast time freezes at 3.75 s, so the book age must top out at 0.71 s.
    prints, spot = _plan_spot(ws, last_s=3)
    books = _books_df([
        {"server_ms": t0 + 3000, "best_bid": 0.80, "best_ask": 0.82},
        {"server_ms": t0 + 3040, "best_bid": 0.74, "best_ask": 0.76},
    ])
    params = _plan_params(exit_buffer=0.0123, exit_min_qty=2.5, exit_fee_unrebated=True,
                          exit_book_max_age_s=0.6)
    simulate_window(
        books, _fills_df([]), window_start=ws, window_end=we, k=50_000.0, up_won=False,
        index_prints=prints, spot_updates=spot,
        config=_plan_cfg(params, use_exit_manager=True),
    )

    assert calls_exit, "exit manager never evaluated"
    for kw in calls_exit:
        assert kw["buffer"] == pytest.approx(0.0123)
        assert kw["min_qty"] == pytest.approx(2.5)
        assert kw["fee_unrebated"] is True
        assert kw["max_book_age_s"] == pytest.approx(0.6)
    ages = [kw["book_age_s"] for kw in calls_exit]
    assert max(ages) == pytest.approx(3.75 - 3.04, abs=1e-9)

    assert calls_block, "blocked_sides never evaluated"
    for kw in calls_block:
        assert kw["size"] == pytest.approx(5.0)
    assert max(kw["resting_bid"] for kw in calls_block) == pytest.approx(5.0)
    assert max(kw["resting_ask"] for kw in calls_block) == pytest.approx(5.0)
