"""Fair value between book frames (audit B5) and single-print interpolation (audit M9)."""

from __future__ import annotations

import math
import random
from dataclasses import replace

import pytest
from scipy.stats import norm

from backtest.sim import _spot_propagated_mid as sim_spot_propagated_mid
from model.discrete import Grid, fair_value, moments
from strategy.live.fair import (
    Fair,
    blend,
    fair,
    logit,
    propagate,
    spot_propagated_mid,
)

# ---- B5: spot propagation -------------------------------------------------------------------

# Recorded-style (book_mid, p_model_now, p_model_at_book) triples.
TRIPLES = [
    (0.52, 0.5312, 0.5260),
    (0.31, 0.2987, 0.3050),
    (0.74, 0.7421, 0.7388),
    (0.9612, 0.9650, 0.9587),
    (0.0425, 0.0391, 0.0446),
    (0.50, 0.5004, 0.4999),
]


def _original_sim_formula(book_mid: float, p_model_now: float,
                          p_model_at_book: float | None) -> float:
    """Reference: the z-space shift Phi(Phi^-1(mid) + dz) (round 6; logit before Dec 7)."""
    if p_model_at_book is None:
        return book_mid
    dz = norm.ppf(p_model_now) - norm.ppf(p_model_at_book)
    if abs(dz) < 1e-12:
        return book_mid
    return min(max(float(norm.cdf(norm.ppf(book_mid) + dz)), 0.01), 0.99)


def _fv(p_model: float, p: float = 0.5) -> Fair:
    return Fair(p_model, p, 12.5, 0.8)


@pytest.mark.parametrize("book_mid,p_now,p_book", TRIPLES)
def test_live_propagate_matches_sim_function(book_mid, p_now, p_book):
    live = propagate(_fv(p_now), book_mid, p_book).p
    sim = sim_spot_propagated_mid(book_mid, p_now, p_book)
    assert live == pytest.approx(sim, abs=1e-12)
    assert live == pytest.approx(_original_sim_formula(book_mid, p_now, p_book), abs=1e-12)
    # The shift is real for these triples, so the match is not trivially the mid.
    assert abs(live - book_mid) > 1e-6


def test_no_shift_returns_book_mid_exactly():
    for book_mid in (0.52, 0.0425, 0.9612, 0.005):
        assert spot_propagated_mid(book_mid, 0.6, 0.6) == book_mid
        assert spot_propagated_mid(book_mid, 0.6, 0.6 + 1e-15) == book_mid
        assert propagate(_fv(0.6), book_mid, 0.6).p == book_mid


def test_missing_book_mid_or_model_value_returns_fv_unchanged():
    fv = _fv(0.61, p=0.6)
    assert propagate(fv, None, 0.6) is fv
    assert propagate(fv, 0.52, None) is fv
    assert spot_propagated_mid(0.52, 0.61, None) == 0.52


def test_clamp_holds_at_extremes():
    # Large positive shift pushes past 0.99.
    assert spot_propagated_mid(0.97, 0.9999, 0.5) == 0.99
    assert propagate(_fv(0.9999), 0.97, 0.5).p == 0.99
    assert sim_spot_propagated_mid(0.97, 0.9999, 0.5) == 0.99
    # Large negative shift pushes below 0.01.
    assert spot_propagated_mid(0.03, 0.0001, 0.5) == 0.01
    assert propagate(_fv(0.0001), 0.03, 0.5).p == 0.01
    assert sim_spot_propagated_mid(0.03, 0.0001, 0.5) == 0.01
    # A mid already at the top, moved further up, is clamped too.
    assert spot_propagated_mid(0.999, 0.9999, 0.9990) == 0.99


def test_clamp_holds_over_random_triples():
    rng = random.Random(20261206)
    for _ in range(2000):
        book_mid = rng.uniform(0.001, 0.999)
        p_now = rng.uniform(0.0001, 0.9999)
        p_book = rng.uniform(0.0001, 0.9999)
        out = spot_propagated_mid(book_mid, p_now, p_book)
        if abs(logit(p_now) - logit(p_book)) >= 1e-12:
            assert 0.01 <= out <= 0.99
        assert out == pytest.approx(sim_spot_propagated_mid(book_mid, p_now, p_book),
                                    abs=1e-12)


def test_propagate_keeps_other_fields():
    fv = Fair(0.55, 0.5, 7.25, -0.3, interpolated=2)
    out = propagate(fv, 0.52, 0.54)
    assert out.p_model == 0.55
    assert out.delta_c_per_bp == 7.25
    assert out.z == -0.3
    assert out.interpolated == 2
    assert out.p != fv.p


# ---- M9: a single missing print is interpolated ---------------------------------------------

WS, WE = 1000.0, 1300.0
NOW = 1250.0
K = 90_000.0
SIGMA = 0.7e-4
S_E_BP = 0.2
MODEL_WEIGHT = 1.0


def _smooth(t: float) -> float:
    """Index prints around K, smooth on the grid so neighbour averages are close."""
    return K + 3.0 * math.sin(t / 37.0)


def _prints(missing=()):
    gaps = {int(round(t)) for t in missing}

    def lookup(t: float) -> float | None:
        if int(round(t)) in gaps:
            return None
        return _smooth(t)

    return lookup


def _run(prints, k=K, now=NOW, i_hat=None):
    i_hat = _smooth(NOW) if i_hat is None else i_hat
    return fair(now, WS, WE, k, prints, i_hat, SIGMA, S_E_BP, None, MODEL_WEIGHT)


def _direct_reference(prints, k=K, now=NOW, i_hat=None) -> Fair:
    """The pre-M9 pipeline: moments, fair_value and blend with no wrapper."""
    i_hat = _smooth(NOW) if i_hat is None else i_hat
    m = moments(now=now, close=Grid(last=WE - 1), open_=Grid(last=WS - 1), k=k,
                prints=prints, i_hat=i_hat, sigma=SIGMA, s_e=S_E_BP * 1e-4 * i_hat)
    fv = fair_value(m, i_hat)
    return Fair(fv.p, blend(fv.p, None, MODEL_WEIGHT), fv.delta_c_per_bp, fv.z)


@pytest.mark.parametrize("k", [K, None])
@pytest.mark.parametrize("gap", [1240, 1245, 1249])  # close grid, all published by `now`
def test_single_missing_print_is_interpolated_to_neighbour_average(k, gap):
    full = _run(_prints(), k=k)
    holed = _run(_prints([gap]), k=k)

    assert full.interpolated == 0
    assert holed.interpolated == 1
    assert holed.p == pytest.approx(full.p, abs=1e-5)

    # The filled value is exactly the neighbour average, so the result equals a full grid
    # in which that print is replaced by its average.
    def filled(t: float) -> float | None:
        if int(round(t)) == gap:
            return 0.5 * (_smooth(t - 1) + _smooth(t + 1))
        return _smooth(t)

    ref = _direct_reference(filled, k=k)
    assert holed.p == pytest.approx(ref.p, abs=1e-12)
    assert holed.z == pytest.approx(ref.z, abs=1e-12)


def test_gap_in_open_grid_is_interpolated_when_k_unknown():
    # With K unknown the opening grid (940..999) enters the mean, so a gap there counts too.
    holed = _run(_prints([980]), k=None)
    assert holed.interpolated == 1


def test_two_adjacent_missing_prints_still_raise():
    with pytest.raises(ValueError, match="missing index print"):
        _run(_prints([1244, 1245]))


def test_two_separate_gaps_each_interpolate():
    full = _run(_prints())
    holed = _run(_prints([1240, 1245]))
    assert holed.interpolated == 2
    assert holed.p == pytest.approx(full.p, abs=1e-5)


def test_no_lookahead_into_an_unpublished_second():
    # The print at `now` has its successor (1251) after `now`. The successor must not be read:
    # the answer is the same whether or not it is published.
    def with_successor(t: float) -> float | None:
        return None if int(round(t)) == 1250 else _smooth(t)

    def without_successor(t: float) -> float | None:
        return None if int(round(t)) in (1250, 1251) else _smooth(t)

    a = _run(with_successor)
    b = _run(without_successor)
    assert a.interpolated == 0
    assert a == b


def test_no_missing_print_is_identical_to_direct_pipeline():
    for k in (K, None):
        got = _run(_prints(), k=k)
        assert got.interpolated == 0
        assert got == _direct_reference(_prints(), k=k)


def test_fair_default_interpolated_is_zero():
    assert Fair(0.5, 0.5, 0.0, 0.0).interpolated == 0
    assert replace(Fair(0.5, 0.5, 0.0, 0.0), interpolated=3).interpolated == 3


def test_shift_is_in_z_space_for_the_probit_model():
    """External review round 6: mid 0.90, model 0.995 at the book, model moves -0.3 in z.
    A logit shift gave 0.796; the z shift prices it at the venue's moneyness: 0.837."""
    p_now = float(norm.cdf(norm.ppf(0.995) - 0.3))
    assert spot_propagated_mid(0.90, p_now, 0.995) == pytest.approx(
        float(norm.cdf(norm.ppf(0.90) - 0.3)), abs=1e-9)
    assert spot_propagated_mid(0.90, p_now, 0.995) == pytest.approx(0.8368, abs=1e-3)
