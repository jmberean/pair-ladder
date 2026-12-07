"""Unit tests for model/volatility.py (Experiment E6)."""

from __future__ import annotations

import math

import numpy as np
import pytest

from model.blend_fit import ewma_sigma
from model.index_recon import rolling_mean
from model.volatility import (
    CHI2_1_QLIKE_FLOOR,
    EvalConfig,
    GjrGarchFit,
    annual_vol_to_var_per_s,
    apply_prior_shrink,
    averaged_window_var_factor,
    clustered_bootstrap_ci,
    eval_seasonality,
    evaluate_models,
    ewma_variance,
    fit_gjr_garch,
    fit_har,
    fit_prior_shrink,
    fit_seasonality,
    gjr_garch_filter,
    gjr_garch_forecast_at_times,
    gjr_garch_horizon_var,
    har_features,
    predict_har,
    qlike_canonical,
    qlike_excess,
    realized_variance,
    var_per_s_to_bp,
    window_seasonality,
)

# ---- 1. Exact discrete variance factor c(H) ----------------------------------------------


@pytest.mark.parametrize("horizon_s", [60, 300, 900])
def test_averaged_window_var_factor_closed_form(horizon_s: int) -> None:
    n = 60
    tail_sum = (n - 1) * (2 * n - 1) / (6.0 * n)  # 19.502777...
    expected_open = (horizon_s - n + 1) + tail_sum
    expected_diff = (horizon_s - n + 1) + 2.0 * tail_sum

    c_open = averaged_window_var_factor(horizon_s, n_prints=n, conditional_at_open=True)
    c_diff = averaged_window_var_factor(horizon_s, n_prints=n, conditional_at_open=False)

    assert c_open == pytest.approx(expected_open, rel=1e-12)
    assert c_diff == pytest.approx(expected_diff, rel=1e-12)


@pytest.mark.parametrize("horizon_s", [60, 300, 900])
def test_averaged_window_var_factor_monte_carlo(horizon_s: int) -> None:
    """Verify both c_open(H) and c_diff(H) against Monte Carlo ABM paths."""
    rng = np.random.default_rng(42)
    n = 60
    n_paths = 25_000
    sigma = 1e-4  # 1 bp/s^0.5
    i0 = 100.0
    # Simulate prints from t = -60 to t = horizon_s - 1 (total length horizon_s + 60)
    # Index 0 is t = -60 (pre-open forecast time), index 59 is t = -1 (open end),
    # index horizon_s + 59 is t = horizon_s - 1 (close end).
    steps = horizon_s + n - 1
    dW = rng.normal(0.0, sigma * i0, size=(n_paths, steps))
    paths = np.empty((n_paths, steps + 1))
    paths[:, 0] = i0
    paths[:, 1:] = i0 + np.cumsum(dW, axis=1)

    a_open = paths[:, :n].mean(axis=1)  # prints -60 .. -1
    i_open = paths[:, n - 1]  # print at -1
    a_close = paths[:, horizon_s : horizon_s + n].mean(axis=1)  # prints H-60 .. H-1

    mc_c_open = float(np.mean(((a_close - i_open) / i0) ** 2) / (sigma**2))
    mc_c_diff = float(np.mean(((a_close - a_open) / i0) ** 2) / (sigma**2))

    c_open = averaged_window_var_factor(horizon_s, n_prints=n, conditional_at_open=True)
    c_diff = averaged_window_var_factor(horizon_s, n_prints=n, conditional_at_open=False)

    # Monte Carlo SE for normal variance is sqrt(2/N) ~ 0.9%, so 4% is ~4.5 sigma
    assert mc_c_open == pytest.approx(c_open, rel=0.04)
    assert mc_c_diff == pytest.approx(c_diff, rel=0.04)


def test_averaged_window_var_factor_overlapping_horizon() -> None:
    """Overlapping grids (H < N) also work cleanly via model/discrete.py."""
    c_overlap = averaged_window_var_factor(30, n_prints=60, conditional_at_open=False)
    assert 0.0 < c_overlap < averaged_window_var_factor(60, n_prints=60, conditional_at_open=False)


# ---- 2. QLIKE properties -----------------------------------------------------------------


def test_qlike_strictly_minimized_at_true_variance() -> None:
    rng = np.random.default_rng(123)
    true_v = 2.5e-8
    y = true_v * (rng.standard_normal(200_000) ** 2)
    grid = true_v * np.array([0.5, 0.75, 0.9, 1.0, 1.1, 1.3, 2.0])
    canon_losses = [float(np.mean(qlike_canonical(np.full_like(y, v), y))) for v in grid]
    excess_losses = [float(np.mean(qlike_excess(np.full_like(y, v), y))) for v in grid]

    assert int(np.argmin(canon_losses)) == 3
    assert int(np.argmin(excess_losses)) == 3
    # At the oracle true variance, excess QLIKE for chi^2_1 equals gamma_EM + log(2)
    assert excess_losses[3] == pytest.approx(CHI2_1_QLIKE_FLOOR, abs=0.02)


def test_qlike_scale_invariance_and_zero_target() -> None:
    y = np.array([0.0, 1e-8, 4e-8, 9e-8])
    v_a = np.array([2e-8, 2e-8, 2e-8, 2e-8])
    v_b = np.array([3e-8, 3e-8, 3e-8, 3e-8])

    diff_s = qlike_canonical(v_a, y) - qlike_canonical(v_b, y)
    # Rescale by 1e8 (converting s^-1 to bp^2/s)
    diff_bp2 = qlike_canonical(v_a * 1e8, y * 1e8) - qlike_canonical(v_b * 1e8, y * 1e8)
    assert np.all(np.isfinite(diff_s))
    np.testing.assert_allclose(diff_s, diff_bp2, rtol=1e-12, atol=1e-12)
    # Excess QLIKE is strictly non-negative and zero iff v_hat == y
    assert np.all(qlike_excess(v_a, y) >= 0.0)
    np.testing.assert_allclose(qlike_excess(v_a, v_a), 0.0, atol=1e-15)


# ---- 3. EWMA & RV parity, recovery, and zero lookahead -----------------------------------


def test_ewma_matches_blend_fit_and_zero_lookahead() -> None:
    rng = np.random.default_rng(7)
    x = 50_000.0 * np.exp(np.cumsum(rng.normal(0.0, 1.5e-4, size=5000)))
    v = ewma_variance(x, ret_s=5, halflife_s=300.0)
    sig_ref = ewma_sigma(x, ret_s=5, halflife_s=300.0)
    np.testing.assert_allclose(np.sqrt(v[5:]), sig_ref[5:], rtol=1e-12)

    # Zero lookahead: corrupting prices after index 2500 must not alter v[:2501]
    x_mod = x.copy()
    x_mod[2501:] *= 1.5
    v_mod = ewma_variance(x_mod, ret_s=5, halflife_s=300.0)
    np.testing.assert_array_equal(v[:2501], v_mod[:2501])


def test_realized_variance_recovery_and_zero_lookahead() -> None:
    rng = np.random.default_rng(11)
    true_sigma = 1.2e-4
    x = 60_000.0 * np.exp(np.cumsum(rng.normal(0.0, true_sigma, size=40_000)))
    rv_sub = realized_variance(x, ret_s=5, window_s=300, subsampled=True)
    rv_grid = realized_variance(x, ret_s=5, window_s=300, subsampled=False)

    assert np.mean(rv_sub[300:]) == pytest.approx(true_sigma**2, rel=0.05)
    assert np.mean(rv_grid[300:]) == pytest.approx(true_sigma**2, rel=0.05)
    # Subsampled RV has strictly lower variance than single-grid RV
    assert np.var(rv_sub[300:]) < np.var(rv_grid[300:])

    # Zero lookahead
    x_mod = x.copy()
    x_mod[1001:] *= 2.0
    rv_sub_mod = realized_variance(x_mod, ret_s=5, window_s=300, subsampled=True)
    rv_grid_mod = realized_variance(x_mod, ret_s=5, window_s=300, subsampled=False)
    np.testing.assert_array_equal(rv_sub[:1001], rv_sub_mod[:1001])
    np.testing.assert_array_equal(rv_grid[:1001], rv_grid_mod[:1001])


# ---- 4. HAR-RV parameter recovery --------------------------------------------------------


def test_har_modes_recover_synthetic_dgp() -> None:
    rng = np.random.default_rng(99)
    n = 8000
    f1 = np.exp(rng.normal(-18.0, 0.8, size=n))
    f2 = np.exp(rng.normal(-18.0, 0.8, size=n))
    f3 = np.exp(rng.normal(-18.0, 0.8, size=n))
    X = np.column_stack([f1, f2, f3])

    # Log-linear DGP with unit sum: true_v = exp(0.15) * f1^0.25 * f2^0.45 * f3^0.30
    true_w = np.array([0.25, 0.45, 0.30])
    true_c = 0.15
    true_v = np.exp(true_c + np.log(X) @ true_w)
    # Realized variance proxy with 60 df (5s RV over 300s)
    y = true_v * (rng.chisquare(60, size=n) / 60.0)

    fit_free = fit_har(X, y, windows_s=(60, 300, 1800), mode="log_qlike", ridge=0.0)
    fit_unit = fit_har(X, y, windows_s=(60, 300, 1800), mode="log_qlike_unit", ridge=0.0)
    fit_ols = fit_har(X, y, windows_s=(60, 300, 1800), mode="log_ols", ridge=0.0)

    np.testing.assert_allclose(fit_free.weights, true_w, atol=0.02)
    np.testing.assert_allclose(fit_unit.weights, true_w, atol=0.02)
    assert sum(fit_unit.weights) == pytest.approx(1.0, abs=1e-12)
    assert fit_unit.intercept == pytest.approx(true_c, abs=0.03)
    np.testing.assert_allclose(fit_ols.weights, true_w, atol=0.02)
    # Bias-corrected log-OLS should have E[y / v_hat] == 1
    p_ols = predict_har(X, fit_ols)
    assert float(np.mean(y / p_ols)) == pytest.approx(1.0, abs=0.01)

    # Linear DGP recovery
    true_lin = 0.2e-8 + 0.3 * f1 + 0.5 * f2 + 0.2 * f3
    y_lin = true_lin * (rng.chisquare(60, size=n) / 60.0)
    fit_lin = fit_har(X, y_lin, windows_s=(60, 300, 1800), mode="linear_qlike")
    p_lin = predict_har(X, fit_lin)
    assert np.all(p_lin > 0.0)
    assert np.corrcoef(p_lin, true_lin)[0, 1] > 0.995


# ---- 5. GJR-GARCH(1,1) recovery, constraints, multi-step, zero lookahead -----------------


def test_gjr_garch_parameter_recovery_and_multistep() -> None:
    rng = np.random.default_rng(2026)
    n = 30_000
    step_s = 10
    true_omega = 5e-9
    true_alpha = 0.06
    true_gamma = 0.08
    true_beta = 0.86
    true_pers = true_alpha + 0.5 * true_gamma + true_beta  # 0.96
    h0 = true_omega / (1.0 - true_pers)

    r = np.empty(n)
    h = np.empty(n)
    h[0] = h0
    z = rng.standard_normal(n)
    r[0] = math.sqrt(h[0]) * z[0]
    for k in range(1, n):
        h[k] = (
            true_omega
            + (true_alpha + true_gamma * (1.0 if r[k - 1] < 0.0 else 0.0)) * (r[k - 1] ** 2)
            + true_beta * h[k - 1]
        )
        r[k] = math.sqrt(h[k]) * z[k]

    # Verify lfilter matches manual loop exactly
    h_filt = gjr_garch_filter(r, true_omega, true_alpha, true_gamma, true_beta, h0)
    np.testing.assert_allclose(h_filt, h, rtol=1e-12, atol=1e-18)

    # Recover parameters via QMLE
    fit = fit_gjr_garch([r], step_s=step_s)
    assert fit.omega > 0.0
    assert fit.alpha >= 0.0
    assert fit.alpha + fit.gamma >= 0.0
    assert fit.beta >= 0.0
    assert fit.persistence < 1.0
    assert fit.alpha == pytest.approx(true_alpha, abs=0.02)
    assert fit.gamma == pytest.approx(true_gamma, abs=0.03)
    assert fit.beta == pytest.approx(true_beta, abs=0.025)
    assert fit.unconditional_var_step == pytest.approx(h0, rel=0.15)

    # Multi-step horizon forecast converges to unconditional per-second variance as H -> inf
    h_high = np.array([3.0 * fit.unconditional_var_step])
    v_1step = gjr_garch_horizon_var(h_high, fit, horizon_s=step_s)[0]
    v_med = gjr_garch_horizon_var(h_high, fit, horizon_s=300)[0]
    v_long = gjr_garch_horizon_var(h_high, fit, horizon_s=100_000)[0]
    assert v_1step == pytest.approx(h_high[0] / step_s, rel=1e-12)
    assert v_1step > v_med > v_long
    assert v_long == pytest.approx(fit.unconditional_var_per_s, rel=0.03)


def test_gjr_garch_forecast_zero_lookahead() -> None:
    rng = np.random.default_rng(55)
    n = 2000
    ts = 1_795_300_000 + np.arange(n, dtype=np.int64)
    x = 50_000.0 * np.exp(np.cumsum(rng.normal(0.0, 1e-4, size=n)))
    fit = GjrGarchFit(omega=2e-9, alpha=0.07, gamma=0.02, beta=0.90, step_s=10)
    fc_times = ts[500:1001:50]
    v1 = gjr_garch_forecast_at_times(x, ts, fit, fc_times, horizon_s=300)

    # Corrupt prices strictly after ts[1000]
    x_mod = x.copy()
    x_mod[1001:] *= 1.8
    v2 = gjr_garch_forecast_at_times(x_mod, ts, fit, fc_times, horizon_s=300)
    np.testing.assert_allclose(v1, v2, rtol=1e-12, atol=0.0)


# ---- 6. Diurnal seasonality & prior shrinkage --------------------------------------------


def test_seasonality_recovers_diurnal_curve() -> None:
    rng = np.random.default_rng(17)
    # 14 days at 5-minute resolution
    ts = 1_795_305_600 + np.arange(14 * 288, dtype=np.int64) * 300
    hours = (ts % 86400) / 3600.0
    true_raw = np.exp(
        0.45 * np.cos(2 * math.pi * (hours - 14.0) / 24.0)
        - 0.2 * np.sin(4 * math.pi * hours / 24.0)
    )
    true_s = true_raw / np.mean(true_raw)
    base_v = 2e-8
    rv_obs = base_v * true_s * (rng.chisquare(60, size=ts.size) / 60.0)

    s_fit = fit_seasonality(ts, rv_obs, kind="fourier", order=2, ridge=1e-4)
    est_s = eval_seasonality(ts, s_fit)
    assert float(np.mean(est_s)) == pytest.approx(1.0, abs=0.01)
    assert np.corrcoef(est_s, true_s)[0, 1] > 0.99
    # Window seasonality stays positive and close to midpoint evaluation
    ws = window_seasonality(ts[:10], 300, s_fit)
    np.testing.assert_allclose(ws, est_s[:10], rtol=0.05)


def test_prior_shrinkage_and_implied_vol_hook() -> None:
    rng = np.random.default_rng(29)
    n = 5000
    true_v = 2e-8
    # Noisy forecast centered on true_v -> optimal linear shrinkage puts weight on accurate prior
    v_noisy = true_v * np.exp(rng.normal(0.0, 0.5, size=n))
    y = true_v * (rng.chisquare(60, size=n) / 60.0)
    s_fit = fit_prior_shrink(v_noisy, y, v_prior=true_v, mode="linear")
    assert s_fit.lam > 0.5

    # Implied-vol hook converts annualized vol (e.g. Deribit DVOL = 0.80) cleanly
    dvol_ann = 0.80
    v_out = apply_prior_shrink(np.array([1e-8]), s_fit, implied_vol_annual=dvol_ann)
    iv_var = annual_vol_to_var_per_s(dvol_ann)
    expected = s_fit.scale * ((1.0 - s_fit.lam) * 1e-8 + s_fit.lam * iv_var)
    assert float(v_out[0]) == pytest.approx(expected, rel=1e-12)
    assert float(var_per_s_to_bp(annual_vol_to_var_per_s(0.562))) == pytest.approx(1.0, rel=0.01)


# ---- 7. End-to-end synthetic walk-forward & LODO evaluation ------------------------------


def test_evaluate_models_synthetic_end_to_end_and_causality() -> None:
    """Run full LODO + walk-forward harness on 7 synthetic days with zero lookahead."""
    rng = np.random.default_rng(314)
    n_days = 7
    n_sec = n_days * 86400
    t0 = 1_795_305_600  # exact UTC midnight

    # Simulate GARCH-like 1s volatility regime shifts (low/high blocks)
    block_len = 1800
    n_blocks = n_sec // block_len
    block_sig = np.exp(rng.normal(math.log(1.2e-4), 0.35, size=n_blocks))
    sig_1s = np.repeat(block_sig, block_len)
    rets = rng.normal(0.0, sig_1s)
    x = 50_000.0 * np.exp(np.cumsum(rets))
    avg = rolling_mean(x, 60)
    avg[:59] = x[:59]

    cfg = EvalConfig(
        horizons=(300,),
        har_windows_s=(60, 300, 1800),
        wf_min_train_days=3,
        bootstrap_reps=200,
        seed=7,
    )
    res = evaluate_models(t0, avg, x, cfg, modes=("lodo", "walk_forward"))

    for mode in ("lodo", "walk_forward"):
        h_res = res["runs"][mode][300]
        assert h_res["n_windows"] > 500
        by_name = {r["model"]: r for r in h_res["results"]}
        for required in (
            "ewma_1s_hl300",
            "ewma_5s_hl300",
            "rv_5s_w1800",
            "har5_unit",
            "gjr_10s",
            "har5_unit_seas_f2",
            "ewma_5s_hl300_prior",
            "har_gjr_blend",
        ):
            assert required in by_name
            row = by_name[required]
            assert math.isfinite(row["qlike_open"])
            assert math.isfinite(row["qlike_diff"])
            assert math.isfinite(row["qlike_rv5"])
            assert row["pct_open_day_lo"] <= row["pct_open"] <= row["pct_open_day_hi"]

    # Check clustered_bootstrap_ci directly
    d = np.array([1.0, 1.0, 2.0, 2.0, 3.0, 3.0])
    cl = np.array([0, 0, 1, 1, 2, 2])
    b = np.full_like(d, 10.0)
    ci = clustered_bootstrap_ci(d, cl, base_loss=b, reps=500, seed=1)
    assert ci["delta"] == pytest.approx(2.0)
    assert ci["pct"] == pytest.approx(20.0)
    assert 10.0 <= ci["pct_lo"] <= 20.0 <= ci["pct_hi"] <= 30.0
    # Verify har_features shape & NaNs only during warmup
    hf = har_features(x[:5000], ret_s=5, windows_s=(60, 300, 1800))
    assert hf.shape == (5000, 3)
    assert np.all(np.isfinite(hf[1800:]))


def test_walk_forward_strict_chronological_causality() -> None:
    """Perturbing future days in the full input array must not affect earlier day forecasts."""
    rng = np.random.default_rng(77)
    n_days = 6
    t0 = 1_795_305_600
    x_clean = 50_000.0 * np.exp(np.cumsum(rng.normal(0.0, 1.2e-4, size=n_days * 86400)))
    x_corrupt = x_clean.copy()
    # Wildly corrupt the last day (day index 5)
    x_corrupt[5 * 86400 :] = x_corrupt[5 * 86400 :] * np.exp(
        np.cumsum(rng.normal(0.0, 2e-3, size=86400))
    )
    ts = t0 + np.arange(n_days * 86400, dtype=np.int64)
    day_idx = ts // 86400
    d_test = int(np.unique(day_idx)[4])  # day 4 (strictly before corrupted day 5)

    # 1. Causal HAR features and fit on days < d_test
    hf_a = har_features(x_clean, ret_s=5, windows_s=(60, 300, 1800))
    hf_b = har_features(x_corrupt, ret_s=5, windows_s=(60, 300, 1800))
    mask_pre = day_idx <= d_test
    np.testing.assert_array_equal(hf_a[mask_pre], hf_b[mask_pre])

    # 2. Causal GJR-GARCH filter & forecast on day 4 when trained on days < 4
    r10_a = np.log(x_clean[10::10] / x_clean[:-10:10])
    r10_b = np.log(x_corrupt[10::10] / x_corrupt[:-10:10])
    t10 = ts[10::10]
    d10 = t10 // 86400
    fit_a = fit_gjr_garch([r10_a[d10 < d_test]], step_s=10)
    fit_b = fit_gjr_garch([r10_b[d10 < d_test]], step_s=10)
    assert fit_a == fit_b

    fc_times = np.arange(d_test * 86400, (d_test + 1) * 86400, 300, dtype=np.int64) - 1
    va = gjr_garch_forecast_at_times(x_clean, ts, fit_a, fc_times, horizon_s=300)
    vb = gjr_garch_forecast_at_times(x_corrupt, ts, fit_b, fc_times, horizon_s=300)
    np.testing.assert_allclose(va, vb, rtol=1e-12, atol=0.0)


