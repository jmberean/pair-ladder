"""build_samples with avg= must use only averages up to each sample's second (Dec 8 fix)."""
import numpy as np

from model.blend_fit import causal_prints
from model.index_recon import rolling_mean


def test_causal_prints_do_not_change_when_later_averages_change():
    rng = np.random.default_rng(1)
    x = 50_000 * np.exp(np.cumsum(rng.normal(0, 1e-4, 4000)))
    avg = np.round(rolling_mean(x), 2)
    avg[:59] = avg[59]
    i = 3000
    a1 = causal_prints(avg, i, 1800)
    avg2 = avg.copy()
    avg2[i + 1:] += 50.0                     # the future changes a lot
    a2 = causal_prints(avg2, i, 1800)
    assert np.array_equal(a1, a2)
    assert a1.size == 1800
    assert abs(a1[-1] - x[i]) / x[i] * 1e4 < 5   # and it is still near the true print (bp)
