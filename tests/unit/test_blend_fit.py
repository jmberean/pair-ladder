"""Index rebuild from the rolling 60-print average, and the blend fit's building blocks."""
import math

import numpy as np
import polars as pl
import pytest
from scipy.special import expit

from model.blend_fit import (
    FitConfig,
    ewma_sigma,
    fit_logistic,
    fit_weight,
    in_band,
    logit,
    market_price,
    report,
)
from model.index_recon import reconstruct, rolling_mean


def random_walk(n: int, sigma_bp: float = 1.0, level: float = 90_000.0, seed: int = 1):
    rng = np.random.default_rng(seed)
    return level * np.exp(np.cumsum(rng.normal(0, sigma_bp * 1e-4, n)))


def test_rebuild_from_rounded_average_is_sub_bp():
    x = random_walk(30_000)
    avg = np.round(rolling_mean(x), 2)[59:]          # the venue's series, cent-rounded
    xh = reconstruct(avg, chunk=10_000, pad=1_000)
    err = (xh[60:] - x[59 + 60:]) / x[59 + 60:] * 1e4
    assert abs(err.mean()) < 0.05 and err.std() < 0.3
    r = np.log(x[59 + 65:] / x[59 + 60:-5])
    rh = np.log(xh[65:] / xh[60:-5])
    assert np.corrcoef(r, rh)[0, 1] > 0.99           # 5 s returns survive (sigma input)


def test_rebuild_is_consistent_with_the_average():
    x = random_walk(5_000, seed=3)
    avg = np.round(rolling_mean(x), 2)[59:]
    xh = reconstruct(avg)
    back = rolling_mean(np.concatenate([x[:59], xh]))[59:]
    # the rebuilt prints reproduce the published average to about the rounding
    assert np.abs(back[60:] - avg[60:]).max() < 0.05


def test_ewma_sigma_matches_the_live_feed_recursion():
    x = random_walk(2_000, sigma_bp=1.5, seed=5)
    got = ewma_sigma(x, 5, 300.0)
    a = 1.0 - 0.5 ** (1.0 / 300.0)
    v = None
    for s in range(5, x.size):                       # strategy/live/index_feed.py on_print
        r = math.log(x[s] / x[s - 5])
        v = r * r / 5 if v is None else (1 - a) * v + a * r * r / 5
        if s in (5, 6, 500, 1999):
            assert got[s] == pytest.approx(math.sqrt(v), rel=1e-9)
    assert np.isnan(got[:5]).all()


def test_market_price_is_the_median_of_the_last_fills_in_the_lookback():
    ts = np.array([1.0, 2.0, 3.0, 8.0, 9.0, 9.5])
    px = np.array([0.50, 0.51, 0.90, 0.60, 0.62, 0.61])
    assert market_price(ts, px, 9.5, 10.0, 3) == (0.61, 6)
    assert market_price(ts, px, 9.5, 1.0, 5) == (0.615, 2)
    assert market_price(ts, px, 20.0, 5.0, 5) == (None, 0)


def test_logistic_and_weight_fits_recover_known_values():
    rng = np.random.default_rng(11)
    n = 40_000
    lm = rng.normal(0, 1.5, n)
    lk = lm + rng.normal(0, 0.6, n)
    y = (rng.random(n) < expit(0.1 + 0.7 * lm + 0.4 * lk)).astype(float)
    b = fit_logistic(np.column_stack([np.ones(n), lm, lk]), y)
    assert b == pytest.approx([0.1, 0.7, 0.4], abs=0.06)
    y2 = (rng.random(n) < expit(0.3 * lm + 0.7 * lk)).astype(float)
    assert fit_weight(lm, lk, y2) == pytest.approx(0.3, abs=0.06)


def _samples(truth: str, windows: int = 600, seed: int = 2) -> pl.DataFrame:
    """Synthetic samples where the outcome follows the model, or the market."""
    rng = np.random.default_rng(seed)
    rows = []
    for w in range(windows):
        day = f"2026-11-{20 + w % 6:02d}"
        for tau in (240, 120, 60, 30):
            lm = rng.normal(0, 1.2)
            lk = lm + rng.normal(0, 0.8)
            p = expit(lm if truth == "model" else lk)
            pk = float(np.clip(expit(lk), 0.01, 0.99))
            rows.append({"slug": f"w{w}", "window_start": w, "tau": tau, "day": day,
                         "y": int(rng.random() < p), "p_model": float(expit(lm)),
                         "z": lm / 1.7, "p_mkt": pk, "n_fills": 5, "sigma_bp": 1.0,
                         "dist_bp": 0.0})
    return pl.DataFrame(rows)


def test_report_applies_the_plan_rule_in_the_band():
    cfg = FitConfig()
    r = report(_samples("model"), cfg, reps=30)
    assert r["b1_reliable_in_band"] and r["live_model_weight"] > 0.5
    r = report(_samples("market"), cfg, reps=30)
    assert not r["b1_reliable_in_band"] and r["live_model_weight"] == 0.0


def test_band_and_logit_helpers():
    df = pl.DataFrame({"p_mkt": [0.5, 0.25, 0.75, 0.05, 0.12]})
    assert in_band(df, FitConfig())["p_mkt"].to_list() == [0.25, 0.75, 0.12]
    assert logit(np.array([0.0, 1.0]), 1e-4) == pytest.approx([-9.21024, 9.21024], abs=1e-4)
