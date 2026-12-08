import numpy as np

from analytics.tape import Series


def test_asof_is_causal():
    s = Series(np.array([1000, 2000, 3000], dtype=np.int64), np.array([1.0, 2.0, 3.0]))
    out = s.asof(np.array([999, 1000, 1999, 2000, 5000]))
    assert np.isnan(out[0])
    assert out[1:].tolist() == [1.0, 1.0, 2.0, 3.0]


def test_asof_with_max_age_drops_stale_values():
    s = Series(np.array([1000, 2000, 10_000], dtype=np.int64), np.array([1.0, 2.0, 3.0]))
    got = s.asof(np.array([2500, 4100, 10_500]), max_age_ms=2000)
    assert got[0] == 2.0 and np.isnan(got[1]) and got[2] == 3.0
    assert s.asof(4100)[0] == 2.0                      # no limit: unchanged behaviour
