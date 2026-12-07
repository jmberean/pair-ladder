"""Unit tests for Section 7.3 IndexNowcaster and Experiment E5 Part 2 proxy analytics."""

from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from analytics.e5_proxy import (
    align_nowcast_to_proxy_1s,
    compare_60s_average,
    error_summary,
    evaluate_windows,
    find_segments,
    near_k_sensitivity,
    resample_proxy_1s,
    rolling_60_average,
    subsecond_alignment_study,
)
from model.nowcast import IndexNowcaster, NowcastParams, evaluate_nowcast

# ---------------------------------------------------------------------------
# IndexNowcaster tests
# ---------------------------------------------------------------------------


def _synth_series(
    n: int = 800,
    *,
    beta_true: float = 1.0,
    bias_bp: float = 0.8,
    phi: float = 0.5,
    noise_bp: float = 0.25,
    spot_vol_bp: float = 1.2,
    seed: int = 42,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Generate synthetic (ts, I, S) with known beta, basis level, and AR(1) persistence."""
    rng = np.random.default_rng(seed)
    ts = np.arange(1_796_000_000, 1_796_000_000 + n, dtype=float)
    r_s = rng.normal(0.0, spot_vol_bp * 1e-4, size=n)
    spot = 50_000.0 * np.exp(np.cumsum(r_s))

    # Basis B_t = mu + phi * (B_{t-1} - mu) + eps_t (in relative units)
    mu = bias_bp * 1e-4
    eps = rng.normal(0.0, noise_bp * 1e-4, size=n)
    b = np.empty(n, dtype=float)
    b[0] = mu + eps[0]
    for k in range(1, n):
        b[k] = mu + phi * (b[k - 1] - mu) + eps[k]

    index = np.empty(n, dtype=float)
    index[0] = spot[0] * (1.0 + b[0])
    for k in range(1, n):
        d_s_rel = (spot[k] - spot[k - 1]) / spot[k - 1]
        # Exact error-correction dynamics with slope beta_true and mean-reverting basis
        r_i = beta_true * d_s_rel + (b[k] - b[k - 1])
        index[k] = index[k - 1] * (1.0 + r_i)
    return ts, index, spot


def test_nowcast_removes_bias_and_beats_baselines() -> None:
    ts, index, spot = _synth_series(
        n=900, beta_true=1.0, bias_bp=1.5, phi=0.45, noise_bp=0.3, seed=7
    )
    comp = evaluate_nowcast(ts, index, spot, warmup=60)

    # Raw spot suffers the +1.5 bp bias; calibrated removes it cleanly
    assert abs(comp.raw_spot.bias_bp - 1.5) < 0.25
    assert abs(comp.calibrated.bias_bp) < 0.05
    # Calibrated beats both raw spot and uncalibrated incremental in RMSE & sd
    assert comp.calibrated.rmse_bp < comp.raw_spot.rmse_bp * 0.5
    assert comp.calibrated.sd_bp < comp.uncalibrated.sd_bp * 0.90
    assert comp.calibrated.passes_e5_1bp is True
    assert comp.calibrated.passes_b4_05bp is True


def test_nowcast_tracks_non_unit_beta() -> None:
    ts, index, spot = _synth_series(
        n=1_000, beta_true=1.25, bias_bp=0.3, phi=0.5, noise_bp=0.2, spot_vol_bp=2.0, seed=11
    )
    nc = IndexNowcaster()
    for t, idx, sp in zip(ts, index, spot, strict=True):
        nc.on_print(float(t), float(idx), spot=float(sp))
    assert nc.beta == pytest.approx(1.25, abs=0.06)

    comp = evaluate_nowcast(ts, index, spot, warmup=80)
    assert comp.calibrated.sd_bp < comp.uncalibrated.sd_bp * 0.75


def test_nowcast_residual_exact_units_and_subsecond_scaling() -> None:
    nc = IndexNowcaster(NowcastParams(calibrated=True, init_beta=1.0, init_kappa=0.5))
    r0 = nc.on_print(100.0, 50_005.0, spot=50_000.0)
    assert r0.i_hat is None and r0.e_usd is None and r0.e_bp is None

    # At dt = 0, b_hat_usd is 0 so prediction equals last_print when S unchanged
    assert nc.b_hat_usd(dt_s=0.0) == pytest.approx(0.0, abs=1e-12)
    assert nc.predict(spot=50_000.0, t=100.0) == pytest.approx(50_005.0, abs=1e-12)

    # At dt = 0.5, b_hat scales smoothly between 0 and full step at dt = 1.0
    b_half = nc.b_hat_usd(dt_s=0.5)
    b_full = nc.b_hat_usd(dt_s=1.0)
    assert b_full < 0.0  # I > S with alpha=0, so basis reverts downward
    assert abs(b_half) < abs(b_full)
    assert b_half < 0.0

    # Fast spot update at 100.5 s moves I_hat immediately
    ih_mid = nc.on_spot(100.5, 50_010.0)
    assert ih_mid is not None
    assert ih_mid == pytest.approx(50_005.0 + 10.0 + b_half, rel=1e-12)

    # New print at 101.0 s scores residual in exact USD and bp
    r1 = nc.on_print(101.0, 50_016.0, spot=50_012.0)
    expected_ih = 50_005.0 + 1.0 * (50_012.0 - 50_000.0) + b_full
    assert r1.i_hat == pytest.approx(expected_ih, rel=1e-12)
    assert r1.e_usd == pytest.approx(50_016.0 - expected_ih, abs=1e-12)
    assert r1.e_bp == pytest.approx((50_016.0 - expected_ih) / 50_016.0 * 1e4, abs=1e-12)


def test_nowcast_strict_zero_lookahead() -> None:
    ts, index, spot = _synth_series(n=200, beta_true=1.1, bias_bp=0.6, phi=0.5, seed=99)
    split = 120

    # Perturb everything AFTER index `split` (and even index[split] itself for i_hat check)
    index_mut = index.copy()
    spot_mut = spot.copy()
    index_mut[split] += 500.0
    index_mut[split + 1 :] *= 1.05
    spot_mut[split + 1 :] *= 0.95

    nc_a = IndexNowcaster()
    nc_b = IndexNowcaster()
    for k in range(split + 1):
        ra = nc_a.on_print(float(ts[k]), float(index[k]), spot=float(spot[k]))
        rb = nc_b.on_print(float(ts[k]), float(index_mut[k]), spot=float(spot_mut[k]))
        # Prediction i_hat[k] must be bit-for-bit identical even though index[split] changed!
        assert ra.i_hat == rb.i_hat
        assert ra.beta == rb.beta
        assert ra.b_hat_usd == rb.b_hat_usd
        if k < split:
            assert ra.e_bp == rb.e_bp


def test_nowcast_gap_resets_without_corrupting_filter() -> None:
    nc = IndexNowcaster(NowcastParams(max_gap_s=5.0))
    for k in range(30):
        nc.on_print(1000.0 + k, 50_000.0 + k, spot=50_000.0 + k)
    beta_before = nc.beta
    updates_before = nc.n_updates

    # 120-second outage with a huge price jump
    r_gap = nc.on_print(1150.0, 52_000.0, spot=52_000.0)
    assert r_gap.i_hat is None
    assert r_gap.e_bp is None
    assert nc.beta == beta_before
    assert nc.n_updates == updates_before

    # Next contiguous second resumes normally
    r_next = nc.on_print(1151.0, 52_001.0, spot=52_001.0)
    assert r_next.i_hat is not None
    assert r_next.e_bp is not None


def test_kill_switch_3_thresholds_and_recovery() -> None:
    # Uncalibrated mode (beta=1, b_hat=0) gives exact deterministic control over residuals e_bp
    p = NowcastParams(
        calibrated=False,
        resid_limit_bp=1.0,
        resid_streak=3,
        s_e_limit_bp=0.5,
        cancel_all_bp=2.0,
        s_e_window=12,
        s_e_min_obs=10,
    )
    nc = IndexNowcaster(p)
    base = 100_000.0  # 1 bp = $10 exactly

    # Initial print + 9 tiny residuals -> still warming up (< 10)
    nc.on_print(0.0, base, spot=base)
    for k in range(1, 10):
        nc.on_print(float(k), base + (0.5 if k % 2 else -0.5), spot=base)
    st = nc.status()
    assert st.ready is False
    assert st.allow_quote is False

    # 10th residual -> healthy & permitted
    nc.on_print(10.0, base, spot=base)
    st = nc.status()
    assert st.ready is True
    assert st.allow_quote is True
    assert st.allow_late_near_50c is True
    assert st.cancel_all is False
    assert st.resid_breach is False
    assert st.s_e_breach is False

    # Inject a 1.3 bp residual (I moves +$13 while S unchanged) -> resid_breach, NOT cancel_all
    nc.on_print(11.0, base + 13.0, spot=base)
    st = nc.status()
    assert st.resid_breach is True
    assert st.cancel_all is False
    assert st.allow_quote is False

    # Inject a 2.5 bp residual (+$25 above previous I with S unchanged) -> cancel_all!
    nc.on_print(12.0, base + 13.0 + 25.0, spot=base)
    st = nc.status()
    assert st.cancel_all is True
    assert st.resid_breach is True
    assert st.allow_quote is False

    # Feed 15 clean 0-residual prints so both last-3 and 12-print rolling s_e clear -> auto recovery
    cur = base + 38.0
    for k in range(13, 28):
        nc.on_print(float(k), cur, spot=base)
    st = nc.status()
    assert st.cancel_all is False
    assert st.resid_breach is False
    assert st.s_e_breach is False
    assert st.allow_quote is True

    # Test pure s_e breach without any single |e| >= 1 bp: alternate +/- 0.7 bp (sd ~ 0.7 bp > 0.5)
    t = 28.0
    for k in range(12):
        delta = 7.0 if k % 2 == 0 else -7.0  # +/- 0.7 bp at $100k
        cur += delta
        nc.on_print(t + k, cur, spot=base)
    st = nc.status()
    assert st.resid_breach is False
    assert st.cancel_all is False
    assert st.s_e_breach is True
    assert st.allow_quote is False


# ---------------------------------------------------------------------------
# analytics/e5_proxy.py tests
# ---------------------------------------------------------------------------


def test_resample_proxy_1s_grid_snapping_and_methods() -> None:
    # Include float-drift timestamps (...001 ms) like Nov 30 early WS recording
    rows = []
    for sec in (1000, 1001, 1002):
        for sub, val in ((0, 100.0 + sec), (200, 200.0 + sec), (800, 800.0 + sec)):
            drift = 1 if sec == 1002 else 0
            rows.append({"calc_ms": sec * 1000 + sub + drift, "raw": val})
    df = pl.DataFrame(rows)

    g0 = resample_proxy_1s(df, method="grid", sub_ms=0)
    assert g0["ts"].to_list() == [1000, 1001, 1002]
    assert g0["price"].to_list() == [1100.0, 1101.0, 1102.0]

    g8 = resample_proxy_1s(df, method="grid", sub_ms=800)
    assert g8["price"].to_list() == [1800.0, 1801.0, 1802.0]

    gm = resample_proxy_1s(df, method="mean")
    assert gm["price"].to_list() == pytest.approx([1366.666667, 1367.666667, 1368.666667], rel=1e-5)

    gle = resample_proxy_1s(df, method="last_le")
    # At ts=1000 -> 1000.000 (1100.0); ts=1001 -> 1001.000 (1101.0); ts=1002 -> 1002.000 (1102.0)
    gle_sub = gle.filter(pl.col("ts").is_between(1000, 1002))
    assert gle_sub["price"].to_list() == [1100.0, 1101.0, 1102.0]

    # REST request-time adjustment
    rest = pl.DataFrame(
        {
            "calc_ms": [1000_300, 1001_250],
            "raw": [50_000.0, 50_010.0],
            "coinbase_lag_ms": [280, 220],
            "kraken_lag_ms": [350, 310],
        }
    )
    gr = resample_proxy_1s(rest, method="rest")
    assert gr["ts"].to_list() == [1000, 1001]
    assert gr["price"].to_list() == [50_000.0, 50_010.0]


def test_rolling_60_average_gap_semantics_and_compare() -> None:
    # 120 contiguous seconds with a 1-second hole at ts=1080
    ts = [t for t in range(1000, 1120) if t != 1080]
    prices = [50_000.0 + (t - 1000) for t in ts]
    s1 = pl.DataFrame({"ts": ts, "price": prices})

    # Strict: no fill -> ts=1059 has valid 60-print mean, ts=1080..1119 are null
    avg_strict = rolling_60_average(s1, n=60, max_fill_gap_s=0)
    v59 = avg_strict.filter(pl.col("ts") == 1059)["avg60"].item()
    assert v59 == pytest.approx(50_000.0 + 29.5)
    assert avg_strict.filter(pl.col("ts") == 1080)["avg60"].item() is None
    assert avg_strict.filter(pl.col("ts") == 1119)["avg60"].item() is None

    # With max_fill_gap_s=1 -> single missing second filled, all ts >= 1059 non-null
    avg_fill = rolling_60_average(s1, n=60, max_fill_gap_s=1)
    assert avg_fill.filter(pl.col("ts") >= 1059)["avg60"].null_count() == 0

    # Compare against synthetic asset_prices shifted by +$1.00
    ap = avg_strict.drop_nulls("avg60").select(t=pl.col("ts"), close=pl.col("avg60") - 1.0)
    stat = compare_60s_average(avg_strict, ap, offset_s=0)
    assert stat is not None
    assert stat.bias_usd == pytest.approx(1.0, abs=1e-9)
    assert stat.sd_usd == pytest.approx(0.0, abs=1e-9)


def test_subsecond_alignment_identifies_t000() -> None:
    rng = np.random.default_rng(123)
    n_sec = 200
    t0 = 1_796_000_000
    # Simulate 200 ms random walk
    steps = rng.normal(0.0, 2.0, size=n_sec * 5)
    px = 50_000.0 + np.cumsum(steps)
    calc_ms = t0 * 1000 + np.arange(n_sec * 5, dtype=np.int64) * 200
    proxy_ws = pl.DataFrame({"calc_ms": calc_ms, "raw": px})

    # Ground-truth BRTI equals the exact :000 ms tick plus tiny 0.05 bp noise
    ref_px = px[0::5] + rng.normal(0.0, 0.25, size=n_sec)
    ref = pl.DataFrame({"ts": np.arange(t0, t0 + n_sec, dtype=np.int64), "brti": ref_px})
    ap = rolling_60_average(ref, value_col="brti").drop_nulls("avg60").select(
        t=pl.col("ts"), close=pl.col("avg60_cent")
    )

    res = subsecond_alignment_study(proxy_ws, reference=ref, asset_prices=ap)
    by_label = {r.label: r for r in res}
    s_t0 = by_label["t.000 (exact whole second)"]
    s_t200 = by_label["t.200 (200 ms after t)"]
    s_mean = by_label["mean over [t.000, t.800]"]
    assert s_t0.vs_reference_1s is not None and s_t200.vs_reference_1s is not None
    assert s_mean.vs_reference_1s is not None
    assert s_t0.vs_reference_1s.sd_bp < s_t200.vs_reference_1s.sd_bp
    assert s_t0.vs_reference_1s.sd_bp < s_mean.vs_reference_1s.sd_bp
    assert s_t0.vs_asset_prices_60s is not None and s_t200.vs_asset_prices_60s is not None
    assert s_t0.vs_asset_prices_60s.sd_bp < s_t200.vs_asset_prices_60s.sd_bp


def test_evaluate_windows_k_close_tie_and_null_k() -> None:
    # Build 1,000 seconds of official asset_prices and proxy avg60 with constant +$1.00 bias
    t0 = 1_796_000_000
    ts = np.arange(t0, t0 + 1_000, dtype=np.int64)
    # Piecewise levels so window 1 goes Up, window 2 ties (pays Up), window 3 goes Down (null K)
    off = np.full(1_000, 50_000.0)
    off[300:] = 50_010.0  # w1 [t0+100..400): K=50000, C=50010 -> Up
    off[699] = 50_010.0   # w2 [t0+400..700): K=50010, C=50010 -> Tie (Up)
    off[700:] = 49_990.0  # w3 [t0+700..1000): K=50010, C=49990 -> Down

    ap = pl.DataFrame({"t": ts, "close": off})
    avg_df = pl.DataFrame({"ts": ts, "avg60": off + 1.0, "avg60_cent": np.round(off + 1.0, 2)})

    markets = pl.DataFrame(
        {
            "product": ["btc-5m", "btc-5m", "btc-5m"],
            "window_start": [t0 + 100, t0 + 400, t0 + 700],
            "window_end": [t0 + 400, t0 + 700, t0 + 1_000],
            "price_to_beat": [50_000.0, 50_010.0, None],
            "up_won": [True, True, False],
        }
    )

    rep = evaluate_windows(avg_df, markets, label="test", product="btc-5m", asset_prices=ap)
    assert rep.n_windows == 3
    assert rep.n_with_stamped_k == 2
    assert rep.outcome_match_proxy_both == 3
    assert rep.outcome_match_stamped_k == 2
    assert rep.k_error is not None and rep.k_error.bias_usd == pytest.approx(1.0)
    # Constant +$1 bias cancels completely in C - K!
    assert rep.diff_error is not None and rep.diff_error.max_abs_usd == pytest.approx(0.0)


def test_near_k_sensitivity_and_causal_asof_alignment() -> None:
    t0 = 1_796_000_000
    # 4 windows with margins +$0.25, -$0.75, +$3.00, -$20.00 at K=50,000
    ap = pl.DataFrame(
        {
            "t": [t0 + 299, t0 + 599, t0 + 899, t0 + 1199],
            "close": [50_000.25, 49_999.25, 50_003.00, 49_980.00],
        }
    )
    m5 = pl.DataFrame(
        {
            "window_start": [t0, t0 + 300, t0 + 600, t0 + 900],
            "window_end": [t0 + 300, t0 + 600, t0 + 900, t0 + 1200],
            "price_to_beat": [50_000.0] * 4,
            "up_won": [True, False, True, False],
        }
    )
    m15 = pl.DataFrame(
        schema={
            "window_start": pl.Int64,
            "window_end": pl.Int64,
            "price_to_beat": pl.Float64,
            "up_won": pl.Boolean,
        }
    )

    err_tight = error_summary(np.array([50_000.5, 50_000.0]), np.array([50_000.0, 50_000.0]))
    err_wide = error_summary(np.array([50_010.0, 49_990.0]), np.array([50_000.0, 50_000.0]))
    s_tight = near_k_sensitivity(m5, m15, ap, proxy_60s_err=err_tight)
    s_wide = near_k_sensitivity(m5, m15, ap, proxy_60s_err=err_wide)
    assert s_tight.n_5m == 4 and s_tight.n_15m == 0
    by_lbl = {b.threshold_label: b for b in s_tight.bands}
    assert by_lbl["|C - K| < $0.50"].btc_5m_count == 1
    assert by_lbl["|C - K| < $1.00"].btc_5m_count == 2
    assert by_lbl["|C - K| < $5.00"].btc_5m_count == 3
    assert s_tight.expected_flip_rate_proxy_both_pct < s_wide.expected_flip_rate_proxy_both_pct

    # Causal asof alignment must strictly pick s_ms < calc_ms (never == or >)
    proxy_ws = pl.DataFrame({"calc_ms": [1_000_000, 1_001_000], "raw": [50_000.0, 50_010.0]})
    nowcast_ws = pl.DataFrame(
        {
            "calc_ms": [999_990, 1_000_000, 1_000_980, 1_001_000, 1_001_010],
            "nowcast": [49_999.0, 99_999.0, 50_009.0, 88_888.0, 77_777.0],
        }
    )
    aligned = align_nowcast_to_proxy_1s(proxy_ws, nowcast_ws)
    assert aligned["spot"].to_list() == [49_999.0, 50_009.0]
    assert aligned["lag_ms"].to_list() == [10, 20]

    # Segment finder splits gaps > max_gap_s
    segs = find_segments(np.array([10, 11, 12, 200, 201]), max_gap_s=60)
    assert len(segs) == 2
    assert (segs[0].start_ts, segs[0].end_ts, segs[0].unique_s) == (10, 12, 3)
    assert (segs[1].start_ts, segs[1].end_ts, segs[1].unique_s) == (200, 201, 2)
