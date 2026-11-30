"""Window-clustered statistics. The window is the statistical unit (CLAUDE.md)."""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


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
