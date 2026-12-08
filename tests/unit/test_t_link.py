"""Student-t link: fits recover known links, and the normal link is the t's limit."""

import numpy as np
import polars as pl
import pytest
from scipy.special import ndtr

from model.t_link import (
    fit_normal,
    fit_t,
    lodo,
    log_loss,
    normal_prob,
    paired_bootstrap,
    reliability,
    t_prob,
)


def _bernoulli(p: np.ndarray, seed: int) -> np.ndarray:
    return (np.random.default_rng(seed).random(p.size) < p).astype(float)


def test_variance_matched_t4_gives_the_reviewer_number():
    # nu = 4 with c = sqrt((nu - 2) / nu) has the normal's variance; at z = -1 the review
    # quotes 11.5% against 15.9% for Phi.
    c = np.sqrt((4 - 2) / 4)
    assert t_prob(-1.0, 4.0, c) == pytest.approx(0.115, abs=0.002)
    assert normal_prob(-1.0, 1.0) == pytest.approx(0.1587, abs=1e-4)


def test_fit_t_recovers_known_t_link_and_beats_normal():
    rng = np.random.default_rng(1)
    z = rng.normal(0.0, 2.0, 20_000)
    y = _bernoulli(t_prob(z, 4.0, 1.2), seed=11)
    nu, c = fit_t(z, y)
    assert abs(nu - 4.0) / 4.0 < 0.3
    assert abs(c - 1.2) / 1.2 < 0.3
    c_n = fit_normal(z, y)
    ll_t = log_loss(y, t_prob(z, nu, c)).mean()
    ll_n = log_loss(y, normal_prob(z, c_n)).mean()
    assert ll_t < ll_n


def test_normal_truth_gives_c_one_and_no_t_gain():
    rng = np.random.default_rng(2)
    z = rng.normal(0.0, 2.0, 20_000)
    y = _bernoulli(ndtr(z), seed=22)
    c_n = fit_normal(z, y)
    assert c_n == pytest.approx(1.0, abs=0.05)
    nu, c = fit_t(z, y)
    ll_t = log_loss(y, t_prob(z, nu, c)).mean()
    ll_n = log_loss(y, normal_prob(z, c_n)).mean()
    assert nu > 15 or abs(ll_t - ll_n) < 0.001


def test_lodo_never_uses_the_held_out_day():
    rng = np.random.default_rng(3)
    n = 1_200
    z = rng.normal(0.0, 2.0, n)
    y = _bernoulli(ndtr(z), seed=33)
    day = np.where(np.arange(n) < n // 2, "2026-12-01", "2026-12-02")
    df = pl.DataFrame({"z": z, "y": y, "day": day})
    base = lodo(df, "t")
    assert base.shape == (n,)
    assert np.all((base > 0) & (base < 1))
    # Flipping the labels of one day must leave that day's own predictions unchanged:
    # they are fitted on the other day only.
    flipped = df.with_columns(y=pl.when(pl.col("day") == "2026-12-01")
                              .then(1.0 - pl.col("y")).otherwise(pl.col("y")))
    again = lodo(flipped, "t")
    np.testing.assert_allclose(again[day == "2026-12-01"], base[day == "2026-12-01"])


def test_lodo_rejects_unknown_link():
    df = pl.DataFrame({"z": [0.0, 1.0], "y": [0.0, 1.0], "day": ["a", "b"]})
    with pytest.raises(ValueError):
        lodo(df, "logit")


def test_paired_bootstrap_of_zero_difference_is_zero():
    d = np.zeros(50)
    cluster = np.repeat(np.arange(10), 5)
    assert paired_bootstrap(d, cluster, reps=200, seed=1) == (0.0, 0.0, 0.0)


def test_paired_bootstrap_interval_brackets_the_estimate():
    rng = np.random.default_rng(4)
    cluster = np.repeat(np.arange(200), 3)
    d = rng.normal(-0.01, 0.05, cluster.size)
    est, lo, hi = paired_bootstrap(d, cluster, reps=300, seed=5)
    assert lo < est < hi


def test_reliability_bins_cover_every_sample():
    p = np.array([0.0, 0.05, 0.55, 0.999, 1.0])
    y = np.array([0.0, 0.0, 1.0, 1.0, 1.0])
    rows = reliability(p, y, bins=10)
    assert len(rows) == 10
    assert sum(r["n"] for r in rows) == p.size
    assert rows[9]["n"] == 2  # 0.999 and 1.0 land in the last bin
