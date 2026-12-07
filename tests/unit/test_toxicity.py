"""Unit tests for analytics/toxicity.py (E7 toxicity signal pipeline)."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import polars as pl
import pytest

from analytics.toxicity import (
    ALL_SIGNALS,
    CB_PERP_PRODUCT,
    CB_SPOT_PRODUCT,
    DIRECTIONAL_SIGNALS,
    align_adverse,
    build_feature_table,
    causal_perp_spot_basis_chg,
    chronological_window_folds,
    coinbase_taker_sign,
    compute_book_markouts,
    detect_hidden_fill_steps,
    evaluate_combined_filter_oos,
    evaluate_signal_filter_oos,
    paired_window_lift_bootstrap,
    power_windows_for_lift,
    prepare_coinbase_trades,
    trailing_signed_flow,
    univariate_predictability,
)


def test_coinbase_maker_side_inversion() -> None:
    """Coinbase `side` is the maker's side: SELL -> taker bought (+1), BUY -> taker sold (-1)."""
    assert coinbase_taker_sign("SELL") == 1.0
    assert coinbase_taker_sign("BUY") == -1.0
    assert coinbase_taker_sign("UNKNOWN_ORDER_SIDE") is None
    assert coinbase_taker_sign(None) is None

    raw = pl.DataFrame(
        {
            "recv_ms": [1000, 1100, 1200, 1300],
            "ts_ns": [1000_000_000, 1100_000_000, 1200_000_000, 1300_000_000],
            "product": [CB_SPOT_PRODUCT] * 4,
            "size": [2.0, 1.0, 5.0, 0.0],
            "side": ["SELL", "BUY", "UNKNOWN_ORDER_SIDE", "SELL"],
        }
    )
    prep = prepare_coinbase_trades(raw)
    assert prep.height == 2
    assert prep["taker_sign"].to_list() == [1.0, -1.0]
    assert prep["size"].to_list() == [2.0, 1.0]


def test_trailing_signed_flow_strict_causality() -> None:
    """Events at or after cutoff_ms (or with exch_ns >= fill_ts_ns) must never leak."""
    ev_recv = np.array([5000, 9000, 9999, 10_000, 10_001], dtype=np.int64)
    ev_ns = np.array(
        [4990_000_000, 8990_000_000, 10_000_000_000, 9995_000_000, 10_000_500_000],
        dtype=np.int64,
    )
    sv = np.array([10.0, 2.0, -100.0, 500.0, 999.0], dtype=float)
    av = np.abs(sv)

    q_ms = np.array([10_000], dtype=np.int64)
    q_ns = np.array([10_000_000_000], dtype=np.int64)

    # Without exchange-time guard: [5000, 9000, 9999] are < 10_000; 10_000 & 10_001 excluded
    imb, vol = trailing_signed_flow(ev_recv, sv, av, q_ms, window_ms=5000)
    assert vol[0] == pytest.approx(10.0 + 2.0 - 100.0)
    assert imb[0] == pytest.approx((10.0 + 2.0 - 100.0) / 112.0)

    # With exchange-time guard: 9999 has ev_ns == q_ns so it is ALSO excluded!
    imb_g, vol_g = trailing_signed_flow(
        ev_recv, sv, av, q_ms, window_ms=5000, event_exch_ns=ev_ns, query_exch_ns=q_ns
    )
    assert vol_g[0] == pytest.approx(12.0)
    assert imb_g[0] == pytest.approx(1.0)

    # With 1s trailing window [9000, 10000): 5000 is outside, 9000 is inside
    imb_1s, vol_1s = trailing_signed_flow(
        ev_recv, sv, av, q_ms, window_ms=1000, event_exch_ns=ev_ns, query_exch_ns=q_ns
    )
    assert vol_1s[0] == pytest.approx(2.0)
    assert imb_1s[0] == pytest.approx(1.0)


def test_feature_table_no_future_leakage_and_directional_alignment() -> None:
    """Future events must not alter past features, and bid vs ask maker fills align oppositely."""
    ws = 1_700_000_000
    we = ws + 300
    t_fill_ms = (ws + 60) * 1000
    t_fill_ns = t_fill_ms * 1_000_000

    # Two identical fills at the same instant, opposite sides:
    # row 0: taker_buys_up=True (maker sold Up -> bullish is adverse +)
    # row 1: taker_buys_up=False (maker bought Up -> bullish is favorable -)
    fills = pl.DataFrame(
        {
            "slug": ["btc-updown-5m-1", "btc-updown-5m-1"],
            "window_start": [ws, ws],
            "window_end": [we, we],
            "up_won": [True, True],
            "ts_ns": [t_fill_ns, t_fill_ns],
            "price": [0.51, 0.49],
            "qty": [10.0, 10.0],
            "taker_buys_up": [True, False],
            "side_source": ["stream", "stream"],
        }
    )

    # Strictly causal pre-fill book (bid_size=80 > ask_size=20 -> bullish touch imb +0.6, spread 2c)
    # Plus post-fill book at t+5s (mid moved up from 0.50 to 0.55)
    base_books = pl.DataFrame(
        {
            "slug": ["btc-updown-5m-1", "btc-updown-5m-1"],
            "recv_ms": [t_fill_ms - 100, t_fill_ms + 5000],
            "server_ms": [t_fill_ms - 150, t_fill_ms + 4950],
            "state": ["MARKET_STATE_OPEN", "MARKET_STATE_OPEN"],
            "best_bid": [0.49, 0.54],
            "best_ask": [0.51, 0.56],
            "bid_size": [80.0, 50.0],
            "ask_size": [20.0, 50.0],
        }
    )

    # All causal bullish signals before t_fill_ms:
    # Coinbase maker SELL = taker BUY (+1)
    base_cb_tr = pl.DataFrame(
        {
            "recv_ms": [t_fill_ms - 6000, t_fill_ms - 200, t_fill_ms - 300],
            "ts_ns": [
                (t_fill_ms - 6010) * 10**6,
                (t_fill_ms - 210) * 10**6,
                (t_fill_ms - 310) * 10**6,
            ],
            "product": [CB_SPOT_PRODUCT, CB_SPOT_PRODUCT, CB_PERP_PRODUCT],
            "size": [1.0, 3.0, 10.0],
            "side": ["SELL", "SELL", "SELL"],
        }
    )
    # Perp basis rises from 0 bps at t-5s to +10 bps at t-100ms (bullish)
    base_cb_tk = pl.DataFrame(
        {
            "recv_ms": [t_fill_ms - 5500, t_fill_ms - 5500, t_fill_ms - 100, t_fill_ms - 100],
            "product": [CB_SPOT_PRODUCT, CB_PERP_PRODUCT, CB_SPOT_PRODUCT, CB_PERP_PRODUCT],
            "best_bid": [49999.0, 49999.0, 49999.0, 50049.0],
            "best_ask": [50001.0, 50001.0, 50001.0, 50051.0],
        }
    )
    base_prints = pl.DataFrame(
        {
            "slug": ["btc-updown-5m-1"],
            "recv_ms": [t_fill_ms - 400],
            "trade_ms": [t_fill_ms - 450],
            "trade_ns": [(t_fill_ms - 450) * 10**6],
            "qty": [25.0],
            "taker_buys_up": [True],
        }
    )
    base_hidden = pl.DataFrame(
        {
            "slug": ["btc-updown-5m-1"],
            "recv_ms": [t_fill_ms - 500],
            "set_ns": [(t_fill_ms - 550) * 10**6],
            "qty": [40.0],
            "direction": [1.0],
        }
    )

    f1 = build_feature_table(
        fills,
        base_books,
        base_prints,
        base_cb_tr,
        base_cb_tk,
        base_hidden,
        require_cb_overlap=False,
    )
    assert f1.height == 2

    # Check directional alignment: maker-short (row 0) gets + for all bullish signals,
    # maker-long (row 1) gets exact negative; undirected book_spread is +2.0c for both.
    for sig in DIRECTIONAL_SIGNALS:
        v_short = float(f1[sig][0])
        v_long = float(f1[sig][1])
        assert v_short > 0.0, f"{sig} should be > 0 for maker-short facing bullish flow"
        assert v_long == pytest.approx(-v_short), f"{sig} should negate for maker-long"
    assert float(f1["book_spread"][0]) == pytest.approx(2.0)
    assert float(f1["book_spread"][1]) == pytest.approx(2.0)
    assert float(f1["book_touch_imb"][0]) == pytest.approx(0.6)
    assert float(f1["perp_spot_basis_chg_5s"][0]) == pytest.approx(10.0)

    # 5s markout: mid moved to 0.55; maker-short sold 0.51 -> -4c; maker-long bought 0.49 -> +6c
    assert float(f1["mo_5s_c"][0]) == pytest.approx(-4.0)
    assert float(f1["mo_5s_c"][1]) == pytest.approx(6.0)
    # Settlement (up_won=True): maker-short (0.51-1)*100 = -49c; maker-long (1-0.49)*100 = +51c
    assert float(f1["mo_settle_c"][0]) == pytest.approx(-49.0)
    assert float(f1["mo_settle_c"][1]) == pytest.approx(51.0)

    # Inject massive adversarial future events AT and AFTER t_fill_ms -> features must NOT change!
    fut_books = pl.concat(
        [
            base_books,
            pl.DataFrame(
                {
                    "slug": ["btc-updown-5m-1"],
                    "recv_ms": [t_fill_ms],
                    "server_ms": [t_fill_ms],
                    "state": ["MARKET_STATE_OPEN"],
                    "best_bid": [0.30],
                    "best_ask": [0.70],
                    "bid_size": [1.0],
                    "ask_size": [9999.0],
                }
            ),
        ]
    )
    fut_cb_tr = pl.concat(
        [
            base_cb_tr,
            pl.DataFrame(
                {
                    "recv_ms": [t_fill_ms, t_fill_ms + 1],
                    "ts_ns": [t_fill_ns, t_fill_ns + 10**6],
                    "product": [CB_SPOT_PRODUCT, CB_PERP_PRODUCT],
                    "size": [1000.0, 1000.0],
                    "side": ["BUY", "BUY"],
                }
            ),
        ]
    )
    fut_cb_tk = pl.concat(
        [
            base_cb_tk,
            pl.DataFrame(
                {
                    "recv_ms": [t_fill_ms, t_fill_ms],
                    "product": [CB_SPOT_PRODUCT, CB_PERP_PRODUCT],
                    "best_bid": [50000.0, 40000.0],
                    "best_ask": [50000.0, 40000.0],
                }
            ),
        ]
    )
    fut_prints = pl.concat(
        [
            base_prints,
            pl.DataFrame(
                {
                    "slug": ["btc-updown-5m-1"],
                    "recv_ms": [t_fill_ms],
                    "trade_ms": [t_fill_ms],
                    "trade_ns": [t_fill_ns],
                    "qty": [99999.0],
                    "taker_buys_up": [False],
                }
            ),
        ]
    )
    fut_hidden = pl.concat(
        [
            base_hidden,
            pl.DataFrame(
                {
                    "slug": ["btc-updown-5m-1"],
                    "recv_ms": [t_fill_ms],
                    "set_ns": [t_fill_ns],
                    "qty": [99999.0],
                    "direction": [-1.0],
                }
            ),
        ]
    )

    f2 = build_feature_table(
        fills, fut_books, fut_prints, fut_cb_tr, fut_cb_tk, fut_hidden, require_cb_overlap=False
    )
    for sig in ALL_SIGNALS:
        assert np.allclose(f1[sig].to_numpy(), f2[sig].to_numpy(), equal_nan=True), (
            f"future leakage detected in {sig}"
        )


def test_hidden_fill_step_detection() -> None:
    """Hidden steps occur when sharesTraded rises with no print in (a.set_ns, b.set_ns]."""
    slug = "btc-updown-5m-test"
    # Tuple: (recv_ms, shares, set_ns, best_bid, bid_qty, best_ask, ask_qty)
    frames = {
        slug: [
            (1000, 100.0, 950_000_000, 0.49, 50.0, 0.51, 50.0),
            # Step 1: +25 shares, NO print, ask shrank 50 -> 25 => hidden BUY (+1.0)
            (1100, 125.0, 1050_000_000, 0.49, 50.0, 0.51, 25.0),
            # Step 2: +40 shares, print IS inside (1050ms, 1150ms] => printed, NOT hidden
            (1200, 165.0, 1150_000_000, 0.49, 50.0, 0.52, 60.0),
            # Step 3: +0 shares (plain requote) => NOT hidden
            (1300, 165.0, 1150_000_000, 0.48, 30.0, 0.52, 60.0),
            # Step 4: +30 shares, NO print, bid moved down 0.48 -> 0.47 => hidden SELL (-1.0)
            (1400, 195.0, 1350_000_000, 0.47, 40.0, 0.52, 60.0),
        ]
    }
    # Print tuple: (trade_ns, recv_ms, qty)
    prints = {
        slug: [
            (1140_000_000, 1210, 40.0),
        ]
    }
    steps = detect_hidden_fill_steps(frames, prints)
    assert steps.height == 2
    assert steps["recv_ms"].to_list() == [1100, 1400]
    assert steps["qty"].to_list() == [25.0, 30.0]
    assert steps["direction"].to_list() == [1.0, -1.0]


def test_oos_markout_filter_and_power_math() -> None:
    """Out-of-sample filter improves markout on toxic signal and matches exact lift math."""
    rng = np.random.default_rng(123)
    n_windows = 10
    per_w = 100
    rows = []
    for w in range(n_windows):
        ws = 1_700_000_000 + w * 300
        sig_good = rng.normal(0.0, 1.0, size=per_w)
        sig_noise = rng.normal(0.0, 1.0, size=per_w)
        # Strong adverse relationship: high sig_good -> very negative markout
        mo_5s = 0.2 - 1.5 * sig_good + rng.normal(0.0, 0.4, size=per_w)
        qty = rng.uniform(5.0, 20.0, size=per_w)
        for i in range(per_w):
            rows.append(
                {
                    "window_start": ws,
                    "qty": float(qty[i]),
                    "cb_spot_flow_5s": float(sig_good[i]),
                    "cb_perp_flow_1s": float(sig_noise[i]),
                    "mo_5s_c": float(mo_5s[i]),
                }
            )
    df = pl.DataFrame(rows)

    # Univariate check
    u_good = univariate_predictability(df, "cb_spot_flow_5s", "mo_5s_c")
    u_noise = univariate_predictability(df, "cb_perp_flow_1s", "mo_5s_c")
    assert u_good.beta_1sd < -1.0
    assert u_good.t_stat < -5.0
    assert abs(u_noise.beta_1sd) < 0.3

    # OOS filter check
    f_good = evaluate_signal_filter_oos(
        df, "cb_spot_flow_5s", "mo_5s_c", skip_frac=0.20, n_folds=5, bootstrap_reps=500, seed=7
    )
    assert f_good.lift_c == pytest.approx(f_good.kept_edge_c - f_good.base_edge_c)
    assert f_good.lift_c > 0.30
    assert f_good.lo_c > 0.10
    assert f_good.passes_e7 is True
    assert f_good.skipped_edge_c < f_good.kept_edge_c
    assert 0.15 <= f_good.skipped_share <= 0.25

    # Combined ridge & equal filters
    f_ridge = evaluate_combined_filter_oos(
        df,
        ["cb_spot_flow_5s", "cb_perp_flow_1s"],
        "mo_5s_c",
        method="ridge",
        skip_frac=0.20,
        n_folds=5,
        bootstrap_reps=500,
        seed=7,
    )
    assert f_ridge.lift_c > 0.30
    assert f_ridge.passes_e7 is True

    f_eq = evaluate_combined_filter_oos(
        df,
        ["cb_spot_flow_5s", "cb_perp_flow_1s"],
        "mo_5s_c",
        method="equal",
        skip_frac=0.20,
        n_folds=5,
        bootstrap_reps=500,
        seed=7,
    )
    assert f_eq.lift_c > 0.15

    # Fold integrity: non-overlapping contiguous chronological test blocks
    folds = chronological_window_folds(df["window_start"].to_numpy(), n_folds=5)
    assert len(folds) == 5
    seen_test = set()
    for tr_w, te_w in folds:
        assert set(tr_w).isdisjoint(set(te_w))
        seen_test.update(te_w.tolist())
    assert len(seen_test) == n_windows

    # Power calculation formula check: sigma_w = 0.05 * sqrt(100) = 0.5 -> ((1.96+0.8416)*0.5/0.1)^2
    w_req = power_windows_for_lift(se_lift_c=0.05, n_windows=100, target_lift_c=0.10)
    assert w_req == pytest.approx((2.80158 * 0.5 / 0.10) ** 2, rel=1e-2)


def test_paired_bootstrap_exact_zero_when_nothing_skipped() -> None:
    win = np.repeat(np.arange(10), 20)
    qty = np.ones(200)
    mo = np.linspace(-5.0, 5.0, 200)
    keep = np.ones(200, dtype=bool)
    st = paired_window_lift_bootstrap(win, qty, mo, keep, reps=200, seed=1)
    assert st["lift_c"] == pytest.approx(0.0)
    assert st["se_lift_c"] == pytest.approx(0.0)
    assert st["skipped_share"] == pytest.approx(0.0)


def test_align_adverse_and_basis_and_markouts_edges() -> None:
    # align_adverse directional vs undirected
    x = np.array([1.0, -2.0])
    tb = np.array([True, False])
    assert np.allclose(align_adverse(x, tb, directional=True), [1.0, 2.0])
    assert np.allclose(align_adverse(x, tb, directional=False), [1.0, -2.0])

    # Empty ticker returns NaN
    empty_tk = pl.DataFrame(
        schema={
            "recv_ms": pl.Int64,
            "product": pl.String,
            "best_bid": pl.Float64,
            "best_ask": pl.Float64,
        }
    )
    res = causal_perp_spot_basis_chg(empty_tk, np.array([10_000], dtype=np.int64))
    assert np.isnan(res[0])

    # Markout uses settlement outcome when fill_ms + horizon >= window_end
    fills = pl.DataFrame(
        {
            "slug": ["s1"],
            "window_start": [1000],
            "window_end": [1010],
            "up_won": [False],
            "fill_ms": [1008_000],
            "price": [0.40],
            "qty": [5.0],
            "taker_buys_up": [True],  # maker sold at 0.40, settles at 0 -> +40c
        }
    )
    empty_books = pl.DataFrame(
        schema={
            "slug": pl.String,
            "server_ms": pl.Int64,
            "best_bid": pl.Float64,
            "best_ask": pl.Float64,
        }
    )
    mo = compute_book_markouts(fills, empty_books, horizons=(1, 5))
    assert float(mo["mo_settle_c"][0]) == pytest.approx(40.0)
    assert float(mo["mo_5s_c"][0]) == pytest.approx(40.0)
    assert mo["mo_1s_c"][0] is None


def test_bounded_signal_upper_tie_skip() -> None:
    """Bounded imbalance with >10% mass at +1.0 skips the +1.0 tail at skip_frac=0.10."""
    rows = []
    for w in range(6):
        ws = 1_700_000_000 + w * 300
        for i in range(100):
            # 15% of fills sit at +1.0 with -4c markout; rest at 0.0 with +0.5c markout
            is_adv = i < 15
            rows.append(
                {
                    "window_start": ws,
                    "qty": 10.0,
                    "hidden_fill_5s": 1.0 if is_adv else 0.0,
                    "mo_5s_c": -4.0 if is_adv else 0.5,
                }
            )
    df = pl.DataFrame(rows)
    res = evaluate_signal_filter_oos(
        df, "hidden_fill_5s", "mo_5s_c", skip_frac=0.10, n_folds=3, bootstrap_reps=200
    )
    assert res.skipped_share == pytest.approx(0.15)
    assert res.kept_edge_c == pytest.approx(0.5)
    assert res.lift_c > 0.6


def test_compliance_no_kalshi_reference_in_toxicity_module() -> None:
    """Legal/compliance guard: analytics/toxicity.py must never reference Kalshi."""
    src = Path("analytics/toxicity.py").read_text(encoding="utf-8")
    assert "kalshi" not in src.lower()
