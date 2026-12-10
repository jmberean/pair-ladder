"""Fair-value formulas checked against the review's formula audit (section 3) and
Appendix B. Each test names the F-number it reproduces."""

from decimal import Decimal

import numpy as np
import pytest

from analytics.power import windows_needed
from ledger.fees import intl_taker_fee, us_taker_fee
from model.continuous import (
    delta_c_per_bp,
    sigma_bp_per_root_s,
    var_close_avg,
    var_d_k_forming,
)
from model.discrete import Grid, fair_value, future_only_var_units, moments

T0, T, L = 1_000_000.0, 1_000_300.0, 60.0


# ---- continuous checks ----------------------------------------------------------------


def test_f5_before_closing_average():
    assert var_close_avg(300) == pytest.approx(260)
    sd = sigma_bp_per_root_s(0.50) * np.sqrt(260)
    assert sd == pytest.approx(14.35, abs=0.01)


def test_f6_inside_average_and_f7_continuity():
    assert var_close_avg(30) == pytest.approx(2.5)
    assert sigma_bp_per_root_s(0.50) * np.sqrt(2.5) == pytest.approx(1.41, abs=0.01)
    assert var_close_avg(60) == pytest.approx(60 / 3)
    assert var_close_avg(60 - 1e-9) == pytest.approx(var_close_avg(60))


@pytest.mark.parametrize(
    ("r", "d50", "d35"),
    [(300, 2.78, 3.97), (240, 3.17, 4.53), (180, 3.79, 5.41), (120, 5.01, 7.16),
     (90, 6.34, 9.06), (60, 10.02, 14.32), (30, 14.17, 20.25), (15, 20.05, 28.64),
     (10, 24.55, 35.07), (5, 34.72, 49.60)],
)
def test_f9_delta_table(r, d50, d35):
    assert delta_c_per_bp(r, 0.50) == pytest.approx(d50, abs=0.01)
    assert delta_c_per_bp(r, 0.35) == pytest.approx(d35, abs=0.01)


def test_f10_k_forming_variance():
    assert var_d_k_forming(60, 300) == pytest.approx(280)  # naive would be 340
    assert var_d_k_forming(600, 300) == pytest.approx(20 + 240 + 20)
    assert var_d_k_forming(1e-9, 300) == pytest.approx(0 + 240 + 20, abs=1e-6)


# ---- discrete model -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("r", "ratio"),
    [(60, 1.03), (30, 1.05), (10, 1.16), (5, 1.32), (3, 1.56), (2, 1.87), (1, 3.00)],
)
def test_appendix_b_discrete_over_continuous(r, ratio):
    times = Grid(last=T).times()
    fut = times[times > T - r] - (T - r)
    v = future_only_var_units(fut, np.full(fut.size, 1 / 60))
    assert v / var_close_avg(r) == pytest.approx(ratio, abs=0.01)


def test_closed_form_d_plus_19_5():
    for d in (0.0, 1.0, 100.0, 241.0):
        offs = d + np.arange(60.0)
        v = future_only_var_units(offs, np.full(60, 1 / 60))
        assert v == pytest.approx(d + 59 * 119 / 360)  # Delta (N-1)(2N-1)/(6N) = 19.5


def no_prints(t):
    return None


def test_before_open_grid_p_is_half():
    m = moments(now=T0 - 120, close=Grid(T), open_=Grid(T0), k=None, prints=no_prints,
                i_hat=90_000.0, sigma=1e-4)
    fv = fair_value(m, 90_000.0)
    assert m.w_future == pytest.approx(0.0)
    assert fv.p == pytest.approx(0.5) and fv.delta_c_per_bp == pytest.approx(0.0)


def test_discrete_delta_matches_continuous_at_open():
    sig = sigma_bp_per_root_s(0.50) * 1e-4
    i = 90_000.0
    m = moments(now=T0, close=Grid(T), open_=None, k=i, prints=no_prints, i_hat=i, sigma=sig)
    fv = fair_value(m, i)
    assert fv.p == pytest.approx(0.5)
    # Discrete var 260.5 vs continuous 260: deltas agree within 0.1%.
    assert fv.delta_c_per_bp == pytest.approx(delta_c_per_bp(300, 0.50), rel=1e-3)


def test_past_prints_enter_with_known_values():
    sig = sigma_bp_per_root_s(0.50) * 1e-4
    k = 90_000.0
    now = T - 30  # 30 of 60 closing prints published, all at K + 10
    def prints(t):
        return k + 10 if t <= now else None
    m = moments(now=now, close=Grid(T), open_=None, k=k, prints=prints, i_hat=k + 10,
                sigma=sig)
    assert m.mean == pytest.approx(10.0)
    assert m.w_future == pytest.approx(0.5)
    expect_units = future_only_var_units(np.arange(1.0, 31.0), np.full(30, 1 / 60))
    assert m.var == pytest.approx(sig**2 * (k + 10) ** 2 * expect_units)
    assert fair_value(m, k + 10).p > 0.5


def test_all_prints_known_ties_go_up():
    k = 90_000.0
    m = moments(now=T + 1, close=Grid(T), open_=None, k=k, prints=lambda t: k, i_hat=k,
                sigma=1e-4)
    assert m.var == 0.0 and fair_value(m, k).p == 1.0
    m2 = moments(now=T + 1, close=Grid(T), open_=None, k=k, prints=lambda t: k - 0.01,
                 i_hat=k, sigma=1e-4)
    assert fair_value(m2, k).p == 0.0


def test_missing_old_print_is_an_error():
    with pytest.raises(ValueError, match="missing index print"):
        moments(now=T - 10, close=Grid(T), open_=None, k=1.0, prints=no_prints, i_hat=1.0,
                sigma=1e-4)


def test_nowcast_error_adds_wf_squared_se_squared():
    a = moments(now=T0, close=Grid(T), open_=None, k=1.0, prints=no_prints, i_hat=1.0,
                sigma=1e-4)
    b = moments(now=T0, close=Grid(T), open_=None, k=1.0, prints=no_prints, i_hat=1.0,
                sigma=1e-4, s_e=2e-5)
    assert b.var - a.var == pytest.approx(1.0 * (2e-5) ** 2)


# ---- fees (F2, F3, F16) ----------------------------------------------------------------


@pytest.mark.parametrize(("p", "cents"), [(0.10, 0.450), (0.30, 1.050), (0.44, 1.232),
                                          (0.50, 1.250), (0.70, 1.050), (0.90, 0.450)])
def test_f3_intl_fee_table(p, cents):
    assert 100 * intl_taker_fee(0.05, 1, p) == pytest.approx(cents, abs=5e-4)


def test_f2_eth_and_us_per_share():
    assert 100 * intl_taker_fee(0.01, 1, 0.5) == pytest.approx(0.25)
    # US API Theta 0.0695 at 50c: 1.74c per contract on a 100-contract order.
    assert us_taker_fee("0.0695", 100, "0.50") == Decimal("1.74")


def test_us_fee_rounds_to_cent_bankers():
    assert us_taker_fee("0.0695", 5, "0.50") == Decimal("0.09")  # exact 8.69c
    assert us_taker_fee("0.1", 1, "0.50") == Decimal("0.02")  # 2.5c -> 2c (half-even)
    assert us_taker_fee("0.14", 1, "0.50") == Decimal("0.04")  # 3.5c -> 4c


def test_f16_effective_cost():
    assert 0.51 + intl_taker_fee(0.05, 1, 0.51) == pytest.approx(0.5225, abs=1e-4)


# ---- power (F25) ----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("sets", "left", "edge", "n"),
    [(50, 10, 0.01, 785), (50, 10, 0.02, 197), (50, 10, 0.03, 88), (50, 25, 0.01, 4906),
     (100, 25, 0.01, 1227), (100, 50, 0.03, 546), (200, 50, 0.02, 307)],
)
def test_f25_power(sets, left, edge, n):
    assert round(windows_needed(edge, sets, left) + 0.4999) == n


def test_exact_60_print_tie_at_k_resolves_up():
    """Codex audit #38: 60 prints equal to K summed in floats gave -1.2e-10 and resolved Down."""
    from model.discrete import Grid, fair_value, moments
    k = 95555.99
    close = Grid(last=1000.0)
    m = moments(now=1001.0, close=close, open_=None, k=k, prints=lambda t: k, i_hat=k,
                sigma=1e-4, s_e=0.0)
    assert m.var == 0.0 and fair_value(m, k).p == 1.0
    m_lo = moments(now=1001.0, close=close, open_=None, k=k, prints=lambda t: k - 0.01, i_hat=k,
                   sigma=1e-4, s_e=0.0)
    assert fair_value(m_lo, k).p == 0.0                     # a cent below K is still Down
