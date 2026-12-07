"""One-second index prints rebuilt from the venue's rolling 60-print average.

Polymarket US publishes the settlement statistic (GET /v1/asset-prices/history, bucket
1S), the mean of the last 60 one-second BRTI prints, for every second since launch
(E5). The prints themselves are licensed and not kept. Fitting the fair value model
(plan 7.3, Phase 2) needs the index at each second, so this inverts the average:

    A[t] = (1/n) sum_{j=0}^{n-1} x[t - j] + rounding (the series is rounded to the cent)

The average fixes x up to a zero-mean pattern of period n, which a random-walk prior
on x pins down: x is the posterior mean under

    minimize  ||M x - A||^2 / r  +  ||D x||^2 / q
    r = tick^2 / 12 (rounding),  q = (sigma x level)^2 (one-second index variance)

M x is the rolling mean and D the first difference. The normal equations are banded
(bandwidth n - 1), solved in overlapping chunks. Accuracy is checked against BRTI
prints saved from the public CF Benchmarks page (`pl fit-blend --check-recon`).
"""

from __future__ import annotations

import numpy as np
from scipy.linalg import solveh_banded


def _normal_bands(m: int, n: int, lam: float) -> np.ndarray:
    """Upper banded form of M'M + lam D'D for m averages over N = m + n - 1 prints."""
    big_n = m + n - 1
    ab = np.zeros((n, big_n))
    j = np.arange(big_n)
    for k in range(n):
        jj = j[: big_n - k]
        lo = np.maximum(0, jj + k - n + 1)
        hi = np.minimum(jj, m - 1)
        cnt = np.maximum(0, hi - lo + 1).astype(float)
        ab[n - 1 - k, k:] = cnt / (n * n)
    d = np.full(big_n, 2.0)
    d[0] = d[-1] = 1.0
    ab[n - 1, :] += lam * d
    ab[n - 2, 1:] += -lam
    return ab


def _rhs(avg: np.ndarray, n: int) -> np.ndarray:
    """M' A: each print collects the averages it enters, divided by n."""
    m = avg.size
    c = np.concatenate(([0.0], np.cumsum(avg)))
    j = np.arange(m + n - 1)
    lo = np.maximum(0, j - n + 1)
    hi = np.minimum(j, m - 1) + 1
    return (c[hi] - c[lo]) / n


def solve_chunk(avg: np.ndarray, n: int, lam: float) -> np.ndarray:
    """Prints for one contiguous run of averages: m + n - 1 values, the first n - 1
    before the first average."""
    base = float(avg.mean())
    a = avg - base
    x = solveh_banded(_normal_bands(a.size, n, lam), _rhs(a, n), check_finite=False)
    return x + base


def reconstruct(avg: np.ndarray, *, n: int = 60, sigma_bp: float = 1.0,
                tick: float = 0.01, chunk: int = 21_600, pad: int = 1_800) -> np.ndarray:
    """x[t] for every second of a contiguous series of averages (same length).

    The first n - 1 seconds only enter a few averages and are less certain."""
    avg = np.asarray(avg, float)
    m = avg.size
    level = float(np.median(avg))
    lam = (tick * tick / 12.0) / (sigma_bp * 1e-4 * level) ** 2
    out = np.empty(m)
    for s in range(0, m, chunk):
        e = min(m, s + chunk)
        lo, hi = max(0, s - pad), min(m, e + pad)
        x = solve_chunk(avg[lo:hi], n, lam)
        # x[k] is the print at second lo - (n - 1) + k
        out[s:e] = x[(s - lo) + n - 1:(e - lo) + n - 1]
    return out


def rolling_mean(x: np.ndarray, n: int = 60) -> np.ndarray:
    """A[t] for t >= n - 1 (NaN before), the forward map, for checks."""
    c = np.concatenate(([0.0], np.cumsum(x)))
    out = np.full(x.size, np.nan)
    out[n - 1:] = (c[n:] - c[:-n]) / n
    return out
