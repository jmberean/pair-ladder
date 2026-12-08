"""Window-clustered statistics. The window is the statistical unit (CLAUDE.md)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from scipy import stats as sp_stats


@dataclass(frozen=True)
class RatioStat:
    """Edge = sum(P) / sum(S) over windows, in cents per share."""

    n_windows: int
    shares: float
    pnl: float
    edge_c: float
    se_c: float
    t: float
    lo_c: float  # bootstrap 2.5%
    hi_c: float  # bootstrap 97.5%


def ratio_stat(pnl_w: np.ndarray, shares_w: np.ndarray, *, reps: int,
               rng: np.random.Generator) -> RatioStat:
    """Ratio estimator with a window-clustered (delta-method) SE and a cluster bootstrap.

    pnl_w and shares_w hold one entry per window in the sample, zeros included, so
    every bucket is resampled over the same set of windows.
    """
    pnl_w = np.asarray(pnl_w, dtype=float)
    shares_w = np.asarray(shares_w, dtype=float)
    n = len(pnl_w)
    S, P = shares_w.sum(), pnl_w.sum()
    if n < 2 or S <= 0:
        nan = float("nan")
        return RatioStat(n, float(S), float(P), nan, nan, nan, nan, nan)
    edge = P / S
    resid = pnl_w - edge * shares_w
    se = np.sqrt(n / (n - 1) * np.sum(resid**2)) / S
    t = edge / se if se > 0 else float("nan")

    lo = hi = float("nan")
    if reps > 0:
        idx = rng.integers(0, n, size=(reps, n))
        bs_S = shares_w[idx].sum(axis=1)
        ok = bs_S > 0
        boot = pnl_w[idx].sum(axis=1)[ok] / bs_S[ok]
        if boot.size:
            lo, hi = np.percentile(boot, [2.5, 97.5])
    return RatioStat(n, float(S), float(P), 100 * edge, 100 * se, float(t),
                     100 * float(lo), 100 * float(hi))


@dataclass(frozen=True)
class MeanStat:
    n: int
    mean: float
    sd: float
    t: float


def mean_stat(x: np.ndarray) -> MeanStat:
    x = np.asarray(x, dtype=float)
    n = len(x)
    if n < 2:
        return MeanStat(n, float(x.mean()) if n else float("nan"), float("nan"), float("nan"))
    sd = float(x.std(ddof=1))
    return MeanStat(n, float(x.mean()), sd, float(x.mean() / (sd / np.sqrt(n))) if sd else
                    float("nan"))


# Webb (2013) six-point weights: mean 0, variance 1, equal probability.
WEBB_WEIGHTS = np.array([-np.sqrt(1.5), -1.0, -np.sqrt(0.5), np.sqrt(0.5), 1.0, np.sqrt(1.5)])


def _cluster_arrays(num_w, den_w) -> tuple[np.ndarray, np.ndarray]:
    num = np.asarray(num_w, dtype=float).reshape(-1)
    den = np.asarray(den_w, dtype=float).reshape(-1)
    if num.shape != den.shape:
        raise ValueError("num_w and den_w need one entry per cluster")
    return num, den


def cluster_t_ratio(num_w, den_w, alpha: float = 0.05) -> tuple[float, float, float, int]:
    """Ratio estimate theta = sum(num_w) / sum(den_w) with a small-sample cluster-t interval.

    One entry per cluster (window), zeros included. Linearise the ratio: the score of cluster w
    is z_w = (num_w - theta * den_w) / mean(den_w). With G clusters the CR1 variance is
    G / (G - 1) * sum(z_w**2) / G**2, so se = sqrt(G / (G - 1) * sum(z_w**2)) / G. Because
    mean(den_w) = S / G (S = sum(den_w)), this equals sqrt(G / (G - 1) * sum(resid_w**2)) / S,
    the delta-method SE that ratio_stat reports. The interval is theta +/- t(G - 1, 1 - alpha/2)
    * se. With few clusters it is wider than a pairs bootstrap, which under-covers there.

    Returns (theta, lo, hi, G - 1). NaNs with G < 2 or sum(den_w) <= 0.
    """
    num, den = _cluster_arrays(num_w, den_w)
    G = len(num)
    S = den.sum()
    if G < 2 or S <= 0:
        nan = float("nan")
        return nan, nan, nan, G - 1
    theta = num.sum() / S
    resid = num - theta * den
    z = resid / den.mean()
    se = np.sqrt(G / (G - 1) * np.sum(z**2)) / G
    half = sp_stats.t.ppf(1 - alpha / 2, G - 1) * se
    return float(theta), float(theta - half), float(theta + half), G - 1


def wild_cluster_ratio(num_w, den_w, alpha: float = 0.05, reps: int = 9999,
                       seed: int = 20261207) -> tuple[float, float, float]:
    """Ratio estimate with a wild cluster bootstrap interval (Webb six-point weights).

    Residuals are resid_w = num_w - theta * den_w. Each replicate draws one Webb weight v_w per
    cluster (each of the six values with probability 1/6) and sets num*_w = theta * den_w +
    v_w * resid_w, so theta* = sum(num*) / sum(den). The interval is the alpha/2 and 1 - alpha/2
    percentiles of theta*. Returns (theta, lo, hi). NaNs with G < 2 or sum(den_w) <= 0.
    """
    if reps < 1:
        raise ValueError("reps must be at least 1")
    num, den = _cluster_arrays(num_w, den_w)
    G = len(num)
    S = den.sum()
    if G < 2 or S <= 0:
        nan = float("nan")
        return nan, nan, nan
    theta = num.sum() / S
    resid = num - theta * den
    rng = np.random.default_rng(seed)
    v = rng.choice(WEBB_WEIGHTS, size=(reps, G))
    num_star = theta * den + v * resid
    theta_star = num_star.sum(axis=1) / S
    lo, hi = np.percentile(theta_star, [100 * alpha / 2, 100 * (1 - alpha / 2)])
    return float(theta), float(lo), float(hi)
