"""Exact fair value of Up on any discrete sampling grid (plan_v2.md section 7.3).

Settlement: D = A_close - K, each the mean of N index prints on its grid; Up wins if
D >= 0. The index follows arithmetic Brownian motion over minutes with per-second
volatility sigma (log units, so the price sd per root-second is sigma x I).

    E[D]   = sum_past w_i I(tau_i) + W_F x I_hat
    Var[D] = sigma^2 I_hat^2 sum_k (u_k - u_{k-1}) (sum_{j>=k} w_j)^2 + W_F^2 s_e^2
    z      = E[D] / sqrt(Var[D]);  p = F_cal(z);  delta = f_cal(z) W_F / sqrt(Var[D])

The print grid is runtime data: the exact timestamps and alignment are what E5 must
confirm (VERIFY), so they are inputs here, never constants.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import numpy as np
from scipy.stats import norm


@dataclass(frozen=True)
class Grid:
    """Print times of one average: `n` prints spaced `spacing` s, the last at `last`."""

    last: float
    n: int = 60
    spacing: float = 1.0

    def times(self) -> np.ndarray:
        return self.last - self.spacing * np.arange(self.n - 1, -1, -1, dtype=float)


@dataclass(frozen=True)
class Moments:
    mean: float  # E[D], price units
    var: float  # Var[D], price units squared
    w_future: float  # W_F: sum of weights of prints not yet published


@dataclass(frozen=True)
class FairValue:
    p: float
    z: float
    delta_c_per_bp: float  # cents of p per bp move of the index
    moments: Moments


def moments(
    *,
    now: float,
    close: Grid,
    open_: Grid | None,
    k: float | None,
    prints: Callable[[float], float | None],
    i_hat: float,
    sigma: float,
    s_e: float = 0.0,
) -> Moments:
    """E[D] and Var[D] at time `now`.

    `prints(t)` returns the published index value at print time t, or None if not yet
    published. If K is known pass `k` (and `open_` is ignored); otherwise pass the open
    grid and the opening prints enter with weight -1/N.
    """
    times: list[np.ndarray] = [close.times()]
    weights: list[np.ndarray] = [np.full(close.n, 1.0 / close.n)]
    # Known prints are summed exactly (math.fsum) before K comes off, so 60 prints equal to K give
    # exactly 0, not -1e-10 (a float tie that resolved Down; Codex audit #38).
    known: list[float] = []
    mean = 0.0
    if k is not None:
        mean -= k
    elif open_ is not None:
        times.append(open_.times())
        weights.append(np.full(open_.n, -1.0 / open_.n))
    else:
        raise ValueError("need k or the open grid")
    t = np.concatenate(times)
    w = np.concatenate(weights)

    fut_t, fut_w = [], []
    for ti, wi in zip(t, w, strict=True):
        v = prints(ti) if ti <= now else None
        if v is None:
            if ti <= now - 5.0:
                # A print this old should exist; quoting on a guess is not allowed.
                raise ValueError(f"missing index print at {ti} (now {now})")
            fut_t.append(ti)
            fut_w.append(wi)
        else:
            known.append(float(wi) * float(v))
    mean += math.fsum(known)
    return _future_moments(mean, np.array(fut_t), np.array(fut_w), now, i_hat, sigma, s_e)


def _future_moments(mean_past: float, fut_t: np.ndarray, fut_w: np.ndarray, now: float,
                    i_hat: float, sigma: float, s_e: float) -> Moments:
    if fut_t.size == 0:
        return Moments(mean_past, 0.0, 0.0)
    order = np.argsort(fut_t, kind="stable")
    u = np.maximum(fut_t[order] - now, 0.0)
    wf = fut_w[order]
    tail = np.cumsum(wf[::-1])[::-1]  # sum of w over prints k..m
    du = np.diff(np.concatenate(([0.0], u)))
    w_f = float(wf.sum())
    var = sigma**2 * i_hat**2 * float(np.sum(du * tail**2)) + w_f**2 * s_e**2
    return Moments(mean_past + w_f * i_hat, var, w_f)


def fair_value(m: Moments, i_hat: float,
               cal: Callable[[float], float] = norm.cdf,
               cal_pdf: Callable[[float], float] = norm.pdf) -> FairValue:
    """p = F_cal(z). With no variance left the outcome is known (ties go Up)."""
    if m.var <= 0.0:
        up = m.mean >= -1e-6        # settlement compares prices in cents: a sub-cent gap is a tie
        return FairValue(1.0 if up else 0.0, float("inf") if up else float("-inf"), 0.0, m)
    sd = np.sqrt(m.var)
    z = m.mean / sd
    delta = cal_pdf(z) * m.w_future / sd  # dp/dI per unit of price
    return FairValue(float(cal(z)), float(z), float(100 * delta * i_hat * 1e-4), m)


def future_only_var_units(offsets: Sequence[float], weights: Sequence[float]) -> float:
    """sum_k (u_k - u_{k-1}) (tail weight)^2, in units of sigma^2 I^2 seconds."""
    m = _future_moments(0.0, np.asarray(offsets, float), np.asarray(weights, float), 0.0,
                        1.0, 1.0, 0.0)
    return m.var
