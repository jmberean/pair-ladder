"""Unit tests for analytics/fair_filter.py on synthetic windows (no recorded data)."""

from __future__ import annotations

import numpy as np
import polars as pl
import pytest

from analytics.fair_filter import decide, filter_path, window_samples
from analytics.tape import Series, WindowTape

START = 1_000
N = 300
T_JUMP = (START + 100) * 1000 + 500      # nowcast update between the 100 s and 101 s frames


def _window(mid: np.ndarray, delta: float = 0.0) -> WindowTape:
    """Venue mid on 1 Hz frames from START, constant delta (cents per bp)."""
    n = mid.size
    t_ms = (START + np.arange(n, dtype=np.int64)) * 1000
    return WindowTape(
        slug="synthetic",
        start=START,
        end=START + n,
        k=0.5,
        up_won=None,
        books=pl.DataFrame({"recv_ms": t_ms}),
        mid=Series(t_ms, np.asarray(mid, dtype=np.float64)),
        grid_s=np.arange(START, START + n, dtype=np.int64),
        p_model=np.full(n, np.nan),
        delta_c_per_bp=np.full(n, delta, dtype=np.float64),
    )


def _spot(levels: np.ndarray) -> Series:
    """BTC nowcast (USD) at half seconds, one value per second from START."""
    t_ms = (START + np.arange(levels.size, dtype=np.int64)) * 1000 + 500
    return Series(t_ms, np.asarray(levels, dtype=np.float64))


def _path(w: WindowTape, spot: Series, tau: float, *, beta: float = 1.0,
          max_dev: float | None = 0.03) -> Series:
    return filter_path(w, spot, tau_s=tau, beta=beta, max_dev=max_dev,
                       t_from_ms=w.start * 1000, t_to_ms=w.end * 1000)


def _mse(w: WindowTape, spot: Series, tau: float, horizon: int = 15) -> float:
    smp = window_samples(w, spot, horizon)
    p = _path(w, spot, tau).asof(smp.t_s * 1000)
    return float(np.mean(((p - smp.m_star) * 100.0) ** 2))


def test_flat_spot_tau_zero_equals_mid_at_every_frame():
    rng = np.random.default_rng(1)
    mid = 0.25 + np.cumsum(rng.choice([-0.001, 0.0, 0.001], N))
    w = _window(mid)
    path = _path(w, _spot(np.full(N, 60_000.0)), tau=0)
    np.testing.assert_allclose(path.asof(w.mid.t_ms), w.mid.v, atol=1e-12)


def test_path_starts_at_first_mid_at_or_after_t_from():
    w = _window(np.full(N, 0.25))
    path = filter_path(w, _spot(np.full(N, 60_000.0)), tau_s=4, beta=1.0,
                       t_from_ms=(START + 10) * 1000 + 300, t_to_ms=(START + 60) * 1000)
    assert path.t_ms[0] == (START + 11) * 1000
    assert path.v[0] == pytest.approx(0.25)


def test_spot_move_is_instant_and_tau_keeps_it_until_mids_pull_back():
    levels = np.full(N, 60_000.0)
    levels[100:] = 60_000.0 * 1.0001                    # +1 bp at 100 s
    w = _window(np.full(N, 0.50), delta=2.0)            # 2 cents per bp -> +0.02 at once
    spot = _spot(levels)
    t_next = (START + 101) * 1000

    flat = _path(w, spot, tau=0)
    assert flat.asof(T_JUMP) == pytest.approx(0.52)
    assert flat.asof(t_next) == pytest.approx(0.50)

    slow = _path(w, spot, tau=4)
    assert slow.asof(T_JUMP) == pytest.approx(0.52)
    assert slow.asof(t_next) == pytest.approx(0.52 + (1 - np.exp(-0.25)) * (0.50 - 0.52))
    assert 0.50 < slow.asof(t_next) < 0.52
    assert 0.50 < slow.asof((START + 110) * 1000) < slow.asof(t_next)

    beta85 = _path(w, spot, tau=4, beta=0.85)
    assert beta85.asof(T_JUMP) == pytest.approx(0.50 + 0.85 * 0.02)


def test_reverting_venue_jump_favours_tau_filter_at_h15():
    mid = np.where((np.arange(N) >= 100) & (np.arange(N) < 105), 0.28, 0.25)
    w = _window(mid)
    spot = _spot(np.full(N, 60_000.0))
    assert _mse(w, spot, tau=4, horizon=15) < _mse(w, spot, tau=0, horizon=15)


def test_permanent_venue_jump_favours_tau_zero_at_h15():
    mid = np.where(np.arange(N) >= 100, 0.28, 0.25)
    w = _window(mid)
    spot = _spot(np.full(N, 60_000.0))
    assert _mse(w, spot, tau=0, horizon=15) <= _mse(w, spot, tau=4, horizon=15)


def test_max_dev_clamp_holds_and_is_off_with_none():
    levels = np.full(N, 60_000.0)
    levels[100:] = 60_000.0 * 1.001                     # +10 bp at 5 cents per bp -> +0.50
    w = _window(np.full(N, 0.25), delta=5.0)
    spot = _spot(levels)
    clamped = _path(w, spot, tau=4, max_dev=0.03)
    assert np.all(np.abs(clamped.v - 0.25) <= 0.03 + 1e-12)
    assert clamped.asof(T_JUMP) == pytest.approx(0.28)
    free = _path(w, spot, tau=4, max_dev=None)
    assert free.asof(T_JUMP) == pytest.approx(0.75)


def test_values_are_clipped_to_probability_range():
    levels = np.full(N, 60_000.0)
    levels[100:] = 60_000.0 * 1.001
    w = _window(np.full(N, 0.985), delta=5.0)
    path = _path(w, _spot(levels), tau=0, max_dev=None)
    assert path.v.max() <= 0.99 + 1e-12
    assert path.asof(T_JUMP) == pytest.approx(0.99)


def _row(tau: float, mse: float, *, gamma: float = 0.5, d: float = -1.0,
         p: float = 0.001) -> dict:
    ref = tau == 0
    return {"tau_s": tau, "beta": 0.85, "max_dev": 0.03, "horizon_s": 30, "mse": mse,
            "reference": ref, "d_disl": None if ref else d, "d_disl_ci": [-2.0, -0.1],
            "p_disl": None if ref else p, "n_disl": 100, "gamma": gamma,
            "gamma_ci": [0.3, 0.7]}


def test_decide_adopts_only_when_dislocation_and_gamma_pass():
    rows = [_row(0, 5.0), _row(4, 4.0), _row(8, 4.5)]
    assert decide(rows)["verdict"] == "adopt tau = 4 s"
    assert decide([_row(0, 5.0), _row(4, 4.0, gamma=0.3)])["verdict"].startswith("none adopted")
    assert decide([_row(0, 3.0), _row(4, 4.0)])["verdict"] == (
        "venue-only moves do not revert; keep tau = 0")
