import numpy as np

from analytics.tape import Series


def test_asof_is_causal():
    s = Series(np.array([1000, 2000, 3000], dtype=np.int64), np.array([1.0, 2.0, 3.0]))
    out = s.asof(np.array([999, 1000, 1999, 2000, 5000]))
    assert np.isnan(out[0])
    assert out[1:].tolist() == [1.0, 1.0, 2.0, 3.0]
