"""Small-sample intervals: cluster-t and wild cluster bootstrap (census/stats.py, kpi.ratio_ci)."""

import numpy as np
import pytest
from scipy import stats as sp_stats

from census.stats import WEBB_WEIGHTS, cluster_t_ratio, ratio_stat, wild_cluster_ratio
from strategy.live import kpi

T_975_DF2 = 4.302652729749463  # t_{0.975, 2}, exact: q * sqrt(2 / (1 - q**2)), q = 0.95


def test_cluster_t_three_equal_windows_with_means_1_2_3():
    theta, lo, hi, df = cluster_t_ratio([1.0, 2.0, 3.0], [1.0, 1.0, 1.0])
    # resid = (-1, 0, 1), sum(resid^2) = 2, G / (G - 1) = 3 / 2, S = 3:
    # se = sqrt(3 / 2 * 2) / 3 = 1 / sqrt(3)
    assert df == 2
    assert theta == pytest.approx(2.0)
    assert lo == pytest.approx(2.0 - T_975_DF2 / np.sqrt(3), rel=1e-9)
    assert hi == pytest.approx(2.0 + T_975_DF2 / np.sqrt(3), rel=1e-9)
    assert (lo, hi) == pytest.approx((-0.4841377117, 4.4841377117), abs=1e-9)
    # scaling each window's numerator and denominator by the same factor changes nothing
    scaled = cluster_t_ratio([10.0, 20.0, 30.0], [10.0, 10.0, 10.0])
    assert scaled[1:3] == pytest.approx((lo, hi), rel=1e-12)


def test_cluster_t_se_equals_the_delta_method_se_of_ratio_stat():
    for seed in range(100):
        rng = np.random.default_rng(seed)
        G = 2 + seed % 29
        den = rng.uniform(50.0, 150.0, G)
        num = 0.004 * den + rng.normal(0.0, 1.0, G)
        theta, lo, hi, df = cluster_t_ratio(num, den)
        se = (hi - lo) / (2 * sp_stats.t.ppf(0.975, G - 1))
        s = ratio_stat(num, den, reps=0, rng=np.random.default_rng(0))
        assert df == G - 1
        assert 100 * se == pytest.approx(s.se_c, rel=1e-10)
        assert 100 * theta == pytest.approx(s.edge_c, rel=1e-10)


def test_webb_weights_have_mean_zero_and_unit_variance():
    assert WEBB_WEIGHTS.mean() == pytest.approx(0.0, abs=1e-15)
    assert (WEBB_WEIGHTS**2).mean() == pytest.approx(1.0, rel=1e-15)


def test_wild_cluster_interval_contains_the_estimate_and_follows_the_webb_algorithm():
    num = np.array([6.0, -2.0, 3.5, 1.0])
    den = np.array([10.0, 12.0, 8.0, 15.0])
    theta, lo, hi = wild_cluster_ratio(num, den, reps=999, seed=7)
    assert theta == pytest.approx(num.sum() / den.sum())
    assert lo < theta < hi
    # the same draws by hand: num* = theta * den + v * resid, interval = percentiles of theta*
    resid = num - theta * den
    v = np.random.default_rng(7).choice(WEBB_WEIGHTS, size=(999, 4))
    star = (theta * den + v * resid).sum(axis=1) / den.sum()
    assert (lo, hi) == pytest.approx(tuple(np.percentile(star, [2.5, 97.5])), rel=1e-12)
    assert wild_cluster_ratio(num, den, reps=999, seed=7) == (theta, lo, hi)


def test_ratio_ci_is_cluster_t_and_flags_few_windows_as_descriptive():
    rows3 = [("w1", 1.0, 1.0), ("w2", 2.0, 1.0), ("w3", 3.0, 1.0)]
    r3 = kpi.ratio_ci(rows3)
    assert r3["method"] == "cluster_t"
    assert r3["descriptive"] is True
    assert r3["n_clusters"] == 3
    assert r3["value"] == pytest.approx(2.0)
    assert r3["lo"] == pytest.approx(-0.4841377117, abs=1e-9)
    assert r3["hi"] == pytest.approx(4.4841377117, abs=1e-9)

    rows12 = [(f"w{i}", 0.5 * i - 2.0, 1.0 + i % 2) for i in range(12)]
    r12 = kpi.ratio_ci(rows12)
    assert r12["method"] == "cluster_t"
    assert r12["descriptive"] is False
    assert r12["n_clusters"] == 12
    assert r12["lo"] < r12["value"] < r12["hi"]


def test_small_sample_edges_give_nan_or_none():
    th, lo, hi, _ = cluster_t_ratio([1.0], [1.0])
    assert np.isnan(th) and np.isnan(lo) and np.isnan(hi)
    assert np.isnan(cluster_t_ratio([1.0, 2.0], [0.0, 0.0])[0])
    assert all(np.isnan(x) for x in wild_cluster_ratio([1.0, 2.0], [0.0, 0.0]))

    one = kpi.ratio_ci([("w1", 1.0, 2.0), ("w1", 1.0, 2.0)])
    assert one["value"] == pytest.approx(0.5)
    assert one["lo"] is None and one["hi"] is None
    assert one["descriptive"] is True
    no_den = kpi.ratio_ci([("a", 1.0, 0.0), ("b", 2.0, 0.0)])
    assert no_den["value"] is None and no_den["lo"] is None and no_den["hi"] is None
