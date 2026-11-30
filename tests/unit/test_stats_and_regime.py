import numpy as np
import pytest

from census.stats import mean_stat, ratio_stat
from metadata.regime import changes, diff, regime_id

BASE = {"fee_schedule": '{"rate":0.05}', "fee_type": "x", "tick": 0.01, "min_size": 5.0,
        "crypto_market_config": "{}", "resolution_source": "s", "description_sha256": "h"}


def test_ratio_stat_point_and_se():
    P = np.array([1.0, -1.0, 2.0, 0.0])
    S = np.array([100.0, 100.0, 100.0, 100.0])
    s = ratio_stat(P, S, reps=0, rng=np.random.default_rng(0))
    assert s.edge_c == pytest.approx(100 * 2 / 400)
    resid = P - (2 / 400) * S
    se = np.sqrt(4 / 3 * (resid**2).sum()) / 400
    assert s.se_c == pytest.approx(100 * se)
    assert s.t == pytest.approx(s.edge_c / s.se_c)


def test_ratio_stat_bootstrap_brackets_point_and_is_seeded():
    rng = np.random.default_rng(1)
    S = rng.uniform(50, 150, 300)
    P = 0.004 * S + rng.normal(0, 1, 300)
    a = ratio_stat(P, S, reps=500, rng=np.random.default_rng(7))
    b = ratio_stat(P, S, reps=500, rng=np.random.default_rng(7))
    assert a == b
    assert a.lo_c < a.edge_c < a.hi_c


def test_ratio_stat_empty_bucket_is_nan():
    s = ratio_stat(np.zeros(5), np.zeros(5), reps=10, rng=np.random.default_rng(0))
    assert np.isnan(s.edge_c)


def test_mean_stat():
    m = mean_stat(np.array([1.0, 2.0, 3.0]))
    assert m.mean == 2.0 and m.sd == 1.0 and m.t == pytest.approx(2 / (1 / np.sqrt(3)))


def test_regime_changes_on_fee_change_only():
    a = dict(BASE, window_start=0, slug="a")
    b = dict(BASE, window_start=300, slug="b")
    c = dict(BASE, window_start=600, slug="c", fee_schedule='{"rate":0.07}')
    assert regime_id(a) == regime_id(b) != regime_id(c)
    assert diff(a, b) == {}
    ch = changes([c, a, b])
    assert len(ch) == 1 and ch[0]["slug"] == "c" and list(ch[0]["diff"]) == ["fee_schedule"]


def test_tick_is_state_not_a_rule_on_intl():
    a = dict(BASE, window_start=0, slug="a")
    b = dict(BASE, window_start=300, slug="b", tick=0.001)
    assert regime_id(a) == regime_id(b)
