"""Volatility models and Experiment E6 evaluation (plan_v2.md sections 7.3 & 11).

All volatility models output causal per-second log-return variance forecasts ``v_hat``
in units of ``s^-1`` (so ``sigma = sqrt(v_hat)`` matches ``model/discrete.py``).

Implemented model families:
  1. EWMA on 1 s, 5 s, and 10 s overlapping returns (matching ``strategy/live/index_feed.py``).
  2. Trailing realized variance (RV) on 5 s and 10 s returns.
  3. HAR-RV (Corsi 2009) on multi-scale RV components (log-QLIKE unconstrained and
     scale-invariant unit-sum, linear non-negative QLIKE, and log-OLS with QLIKE bias
     correction).
  4. GJR-GARCH(1,1) on 10 s and 60 s returns via analytical-gradient Gaussian QMLE
     (``scipy.optimize.minimize(..., method="SLSQP")`` with strict positivity and
     covariance-stationarity constraints) and exact multi-step horizon averaging.
  5. Diurnal (Fourier & 4-hour block) and optional weekend seasonality, fit strictly on
     training days by convex QLIKE and combined via Andersen-Bollerslev
     deseasonalize -> model -> reseasonalize (``sigma_t^2 = seasonal(t) * g_t``).
  6. Long-run / implied-vol prior shrinkage (rolling prior tuned by QLIKE, with an
     optional ``implied_vol_annual`` hook for future Deribit DVOL integration).

Evaluation follows plan_v2.md E6:
  - Primary target: QLIKE on the realized variance of the 60-print settlement average
    over horizons H in {60, 300, 900} s, normalized by the exact discrete ABM variance
    factor c(H) from ``model/discrete.py``:
      * ``avg_open``: forecast at window open ``t - 1`` against
        ``((A[t+H-1] - I[t-1]) / I[t-1])^2 / c_open(H)`` (exact live fair-value target).
      * ``avg_diff``: forecast pre-open at ``t - 60`` against
        ``((A[t+H-1] - A[t-1]) / I[t-60])^2 / c_diff(H)`` (uses raw official series A
        with zero overlap leakage from the opening average).
  - Secondary diagnostic: direct 5 s realized variance over ``(t - 1, t + H - 1]``.
  - Strict out-of-sample cross-validation (leave-one-day-out and chronological expanding
    walk-forward) with day-clustered and window-clustered bootstrap 95% CIs.
"""

from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import polars as pl
from scipy.optimize import minimize
from scipy.signal import lfilter

from model.discrete import Grid, moments
from model.index_recon import reconstruct

SECONDS_PER_YEAR: float = 365.25 * 86400.0
CHI2_1_QLIKE_FLOOR: float = 0.5772156649015329 + math.log(2.0)  # E[Z^2 - log(Z^2) - 1]
DEFAULT_HORIZONS: tuple[int, ...] = (60, 300, 900)
DEFAULT_HAR_WINDOWS: tuple[int, ...] = (60, 300, 1800, 21600)


# ---- unit conversions & exact discrete variance factors ----------------------------------


def annual_vol_to_var_per_s(vol_annual: float | np.ndarray) -> float | np.ndarray:
    """Convert annualized volatility (e.g. 0.60 for 60%) to per-second variance (s^-1)."""
    return (vol_annual * vol_annual) / SECONDS_PER_YEAR


def var_per_s_to_bp(var_per_s: float | np.ndarray) -> float | np.ndarray:
    """Convert per-second variance (s^-1) to per-root-second volatility in bp."""
    return np.sqrt(np.maximum(var_per_s, 0.0)) * 1e4


def averaged_window_var_factor(
    horizon_s: int,
    n_prints: int = 60,
    *,
    conditional_at_open: bool = True,
) -> float:
    """Exact ABM discrete variance factor c(H) in units of ``sigma^2 * I^2`` seconds.

    For a window ``[t, t + H]`` settled on the mean of ``n_prints`` 1-second prints:
      - ``conditional_at_open=True``: forecast at ``t - 1`` (when K = A[t-1] is known);
        target innovation is ``A[t+H-1] - I[t-1]``. For ``H >= n_prints``:
        ``c_open(H) = (H - N + 1) + (N - 1)(2N - 1) / (6N)`` (``H - 39.4972`` for N=60).
      - ``conditional_at_open=False``: forecast pre-open at ``t - n_prints`` (before the
        opening average starts forming); target is ``A[t+H-1] - A[t-1]``. For
        ``H >= n_prints``:
        ``c_diff(H) = (H - N + 1) + 2 (N - 1)(2N - 1) / (6N)`` (``H - 19.9944`` for N=60).
    """
    if horizon_s <= 0 or n_prints <= 0:
        raise ValueError("horizon_s and n_prints must be positive")
    close = Grid(last=float(horizon_s - 1), n=n_prints, spacing=1.0)
    if conditional_at_open:
        m = moments(
            now=-1.0,
            close=close,
            open_=None,
            k=0.0,
            prints=lambda _: None,
            i_hat=1.0,
            sigma=1.0,
        )
    else:
        open_ = Grid(last=-1.0, n=n_prints, spacing=1.0)
        m = moments(
            now=float(-n_prints),
            close=close,
            open_=open_,
            k=None,
            prints=lambda _: None,
            i_hat=1.0,
            sigma=1.0,
        )
    return float(m.var)


# ---- loss functions ----------------------------------------------------------------------


def qlike_canonical(v_hat: np.ndarray, y: np.ndarray, *, floor: float = 1e-16) -> np.ndarray:
    """Patton (2011) canonical QLIKE: ``y / v_hat + log(v_hat)``.

    Strictly minimized in expectation at ``v_hat = E[y]`` and well-defined even at ``y = 0``.
    Differences ``qlike_canonical(v_a, y) - qlike_canonical(v_b, y)`` are scale-invariant.
    """
    vh = np.maximum(np.asarray(v_hat, float), floor)
    yv = np.maximum(np.asarray(y, float), 0.0)
    return yv / vh + np.log(vh)


def qlike_excess(v_hat: np.ndarray, y: np.ndarray, *, floor: float = 1e-16) -> np.ndarray:
    """Scale-invariant non-negative QLIKE: ``y / v_hat - log(y / v_hat) - 1 >= 0``."""
    vh = np.maximum(np.asarray(v_hat, float), floor)
    yv = np.maximum(np.asarray(y, float), floor)
    ratio = yv / vh
    return ratio - np.log(ratio) - 1.0


# ---- causal base variance estimators -----------------------------------------------------


def ewma_variance(
    x: np.ndarray,
    ret_s: int = 1,
    halflife_s: float = 300.0,
    *,
    scale_factors: np.ndarray | None = None,
) -> np.ndarray:
    """Causal per-second variance EWMA matching ``strategy/live/index_feed.py``.

    Updates every second using overlapping ``ret_s``-second log returns with
    ``alpha = 1 - 0.5**(1 / halflife_s)``. If ``scale_factors`` is provided (e.g. a
    seasonal variance multiplier ``s[t]``), observations are divided by ``scale_factors``
    before filtering (deseasonalized EWMA).
    """
    x = np.asarray(x, float)
    if ret_s < 1 or halflife_s <= 0.0:
        raise ValueError("ret_s must be >= 1 and halflife_s > 0")
    if x.size <= ret_s:
        return np.full(x.size, np.nan)
    r = np.log(x[ret_s:] / x[:-ret_s])
    obs = (r * r) / float(ret_s)
    if scale_factors is not None:
        sf = np.asarray(scale_factors, float)
        obs = obs / np.maximum(sf[ret_s:], 1e-12)
    alpha = 1.0 - 0.5 ** (1.0 / float(halflife_s))
    v = np.full(x.size, np.nan)
    v[ret_s] = obs[0]
    if obs.size > 1:
        out, _ = lfilter([alpha], [1.0, -(1.0 - alpha)], obs[1:], zi=[(1.0 - alpha) * obs[0]])
        v[ret_s + 1 :] = out
    return v


def realized_variance(
    x: np.ndarray,
    ret_s: int = 5,
    window_s: int = 300,
    *,
    subsampled: bool = True,
    scale_factors: np.ndarray | None = None,
) -> np.ndarray:
    """Causal trailing realized variance (per-second units) over ``window_s`` seconds.

    At index ``i >= window_s``, uses only prices in ``[i - window_s, i]``.
    When ``subsampled=True`` (default), averages ``r_{ret_s}^2 / ret_s`` over all
    ``window_s - ret_s + 1`` overlapping ``ret_s``-second returns inside the trailing
    window (Zhang-Mykland-Ait-Sahalia subsampled RV, unbiased and lower variance than a
    single grid). When ``subsampled=False``, sums non-overlapping ``ret_s``-second returns
    aligned to ``i``.
    """
    x = np.asarray(x, float)
    if ret_s < 1 or window_s < ret_s:
        raise ValueError("need ret_s >= 1 and window_s >= ret_s")
    n = x.size
    out = np.full(n, np.nan)
    if n <= window_s:
        return out
    obs = np.zeros(n)
    r = np.log(x[ret_s:] / x[:-ret_s])
    obs[ret_s:] = (r * r) / float(ret_s)
    if scale_factors is not None:
        sf = np.asarray(scale_factors, float)
        obs[ret_s:] /= np.maximum(sf[ret_s:], 1e-12)
    if subsampled:
        m_obs = window_s - ret_s + 1
        cs = np.concatenate(([0.0], np.cumsum(obs)))
        idx = np.arange(window_s, n)
        out[idx] = (cs[idx + 1] - cs[idx + 1 - m_obs]) / float(m_obs)
    else:
        n_steps = window_s // ret_s
        for offset in range(ret_s):
            grid = obs[offset::ret_s]
            if grid.size <= n_steps:
                continue
            cs = np.concatenate(([0.0], np.cumsum(grid)))
            vals = (cs[n_steps + 1 :] - cs[1:-n_steps]) / float(n_steps)
            target_idx = offset + np.arange(n_steps, grid.size) * ret_s
            valid = target_idx >= window_s
            out[target_idx[valid]] = vals[valid]
    return out


# ---- HAR-RV ------------------------------------------------------------------------------


@dataclass(frozen=True)
class HarFit:
    intercept: float
    weights: tuple[float, ...]
    windows_s: tuple[int, ...]
    ret_s: int
    mode: str  # "log_qlike" | "log_qlike_unit" | "linear_qlike" | "log_ols"
    feature_floor: float = 1e-14


def har_features(
    x: np.ndarray,
    *,
    ret_s: int = 5,
    windows_s: tuple[int, ...] = DEFAULT_HAR_WINDOWS,
    scale_factors: np.ndarray | None = None,
) -> np.ndarray:
    """Matrix of shape ``(len(x), len(windows_s))`` of causal trailing RV components."""
    cols = [
        realized_variance(x, ret_s=ret_s, window_s=w, subsampled=True, scale_factors=scale_factors)
        for w in windows_s
    ]
    return np.column_stack(cols)


def _fit_log_qlike_design(
    X: np.ndarray, y: np.ndarray, *, ridge: float = 1e-4
) -> np.ndarray:
    """Globally convex QLIKE fit of ``log v_hat = w[0] + X @ w[1:]``."""
    X1 = np.column_stack([np.ones(X.shape[0]), X])
    yv = np.maximum(np.asarray(y, float), 0.0)
    w0 = np.zeros(X1.shape[1])
    w0[0] = math.log(max(float(np.mean(yv)), 1e-14))

    def obj_grad(w: np.ndarray) -> tuple[float, np.ndarray]:
        eta = np.clip(X1 @ w, -35.0, 10.0)
        ratio = yv * np.exp(-eta)
        pen = 0.5 * ridge * float(np.sum(w[1:] ** 2))
        val = float(np.mean(ratio + eta)) + pen
        grad = (X1.T @ (1.0 - ratio)) / float(yv.size)
        grad[1:] += ridge * w[1:]
        return val, grad

    res = minimize(obj_grad, w0, jac=True, method="BFGS")
    return res.x


def fit_har(
    rv_matrix: np.ndarray,
    y: np.ndarray,
    *,
    windows_s: tuple[int, ...] = DEFAULT_HAR_WINDOWS,
    ret_s: int = 5,
    mode: str = "log_qlike_unit",
    ridge: float = 1e-4,
    feature_floor: float = 1e-14,
) -> HarFit:
    """Fit HAR-RV strictly on training observations ``(rv_matrix, y)``.

    Modes:
      - ``log_qlike``: globally convex QLIKE on ``log(RV)`` features.
      - ``log_qlike_unit``: scale-invariant Log-HAR with ``sum(weights) = 1``.
      - ``linear_qlike``: non-negative linear HAR ``v = b0 + sum b_j RV_j`` by QLIKE.
      - ``log_ols``: OLS on ``log(RV)`` with exact QLIKE Jensen bias correction.
    """
    X_raw = np.asarray(rv_matrix, float)
    yv = np.asarray(y, float)
    ok = np.all(np.isfinite(X_raw), axis=1) & np.isfinite(yv) & (yv >= 0.0)
    X_raw, yv = X_raw[ok], yv[ok]
    if X_raw.shape[0] < X_raw.shape[1] + 5:
        raise ValueError("insufficient valid observations to fit HAR")

    if mode == "log_qlike":
        X_log = np.log(np.maximum(X_raw, feature_floor))
        w = _fit_log_qlike_design(X_log, yv, ridge=ridge)
        return HarFit(float(w[0]), tuple(float(v) for v in w[1:]), windows_s, ret_s, mode,
                      feature_floor)

    if mode == "log_qlike_unit":
        X_log = np.log(np.maximum(X_raw, feature_floor))
        k = X_log.shape[1]
        base = X_log[:, -1]
        D = X_log[:, :-1] - base[:, None]
        X1 = np.column_stack([np.ones(X_log.shape[0]), D])
        w0 = np.zeros(k)
        if k > 1:
            w0[1:] = 1.0 / float(k)

        def obj_grad(w: np.ndarray) -> tuple[float, np.ndarray]:
            eta = np.clip(base + X1 @ w, -35.0, 10.0)
            ratio = yv * np.exp(-eta)
            pen = 0.5 * ridge * float(np.sum(w[1:] ** 2))
            val = float(np.mean(ratio + eta)) + pen
            grad = (X1.T @ (1.0 - ratio)) / float(yv.size)
            grad[1:] += ridge * w[1:]
            return val, grad

        res = minimize(obj_grad, w0, jac=True, method="BFGS").x
        w_first = res[1:]
        w_last = 1.0 - float(np.sum(w_first))
        weights = tuple(float(v) for v in np.concatenate([w_first, [w_last]]))
        return HarFit(float(res[0]), weights, windows_s, ret_s, mode, feature_floor)

    if mode == "linear_qlike":
        scale = max(float(np.mean(yv)), feature_floor)
        Xs = X_raw / scale
        ys = yv / scale
        k = Xs.shape[1]

        def obj_grad(w: np.ndarray) -> tuple[float, np.ndarray]:
            v = w[0] + Xs @ w[1:]
            if np.any(v <= 1e-12):
                return 1e12, np.zeros_like(w)
            val = float(np.mean(ys / v + np.log(v)))
            d = (1.0 / v - ys / (v * v)) / float(ys.size)
            return val, np.concatenate(([float(np.sum(d))], Xs.T @ d))

        w0 = np.concatenate(([0.1], np.full(k, 0.9 / float(k))))
        bounds = [(1e-5, 10.0)] + [(0.0, 10.0)] * k
        res = minimize(obj_grad, w0, jac=True, method="L-BFGS-B", bounds=bounds).x
        return HarFit(float(res[0] * scale), tuple(float(v) for v in res[1:]), windows_s, ret_s,
                      mode, feature_floor)

    if mode == "log_ols":
        X_log = np.log(np.maximum(X_raw, feature_floor))
        y_log = np.log(np.maximum(yv, feature_floor))
        X1 = np.column_stack([np.ones(X_log.shape[0]), X_log])
        eye = np.eye(X1.shape[1])
        eye[0, 0] = 0.0
        w = np.linalg.solve(X1.T @ X1 + ridge * X1.shape[0] * eye, X1.T @ y_log)
        # Exact QLIKE Jensen bias correction: minimize E[y / (e^dc * v_tilde) + dc]
        pred_raw = np.exp(np.clip(X1 @ w, -35.0, 10.0))
        dc = math.log(max(float(np.mean(yv / pred_raw)), feature_floor))
        return HarFit(float(w[0] + dc), tuple(float(v) for v in w[1:]), windows_s, ret_s, mode,
                      feature_floor)

    raise ValueError(f"unknown HAR mode: {mode}")


def predict_har(rv_matrix: np.ndarray, fit: HarFit) -> np.ndarray:
    """Predict per-second variance from a causal HAR feature matrix."""
    X_raw = np.asarray(rv_matrix, float)
    w = np.asarray(fit.weights, float)
    if fit.mode == "linear_qlike":
        return np.maximum(fit.intercept + X_raw @ w, fit.feature_floor)
    X_log = np.log(np.maximum(X_raw, fit.feature_floor))
    return np.exp(np.clip(fit.intercept + X_log @ w, -35.0, 10.0))


# ---- GJR-GARCH(1,1) ----------------------------------------------------------------------


@dataclass(frozen=True)
class GjrGarchFit:
    omega: float       # per step_s variance constant
    alpha: float       # symmetric ARCH coefficient
    gamma: float       # asymmetric negative-shock leverage coefficient
    beta: float        # GARCH persistence coefficient
    step_s: int        # return sampling interval in seconds

    @property
    def persistence(self) -> float:
        return self.alpha + 0.5 * self.gamma + self.beta

    @property
    def unconditional_var_step(self) -> float:
        denom = max(1.0 - self.persistence, 1e-6)
        return self.omega / denom

    @property
    def unconditional_var_per_s(self) -> float:
        return self.unconditional_var_step / float(self.step_s)


def gjr_garch_filter(
    returns: np.ndarray,
    omega: float,
    alpha: float,
    gamma: float,
    beta: float,
    h0: float,
) -> np.ndarray:
    """Causal one-step-ahead conditional variance ``h[k] = E[r[k]^2 | F_{k-1}]``.

    Uses C-level ``scipy.signal.lfilter`` for exact O(N) filtering:
        ``h[k] = omega + (alpha + gamma * 1_{r[k-1] < 0}) * r[k-1]^2 + beta * h[k-1]``.
    """
    r = np.asarray(returns, float)
    h = np.empty(r.size, dtype=float)
    if r.size == 0:
        return h
    h[0] = h0
    if r.size == 1:
        return h
    r_prev = r[:-1]
    u = omega + (alpha + gamma * (r_prev < 0.0)) * (r_prev * r_prev)
    out, _ = lfilter([1.0], [1.0, -beta], u, zi=[beta * h0])
    h[1:] = out
    return h


def fit_gjr_garch(
    return_segments: list[np.ndarray],
    *,
    step_s: int = 10,
    max_persistence: float = 0.9995,
) -> GjrGarchFit:
    """Fit GJR-GARCH(1,1) by Gaussian QMLE using analytical-gradient SLSQP.

    Accepts a list of contiguous return segments (e.g. before and after a held-out day)
    so no artificial jump return is ever created across a fold boundary. Enforces:
        ``omega > 0``, ``alpha >= 0``, ``alpha + gamma >= 0``, ``beta >= 0``,
        ``alpha + 0.5 * gamma + beta <= max_persistence``.
    """
    segs_raw = [np.asarray(s, float) for s in return_segments if len(s) > 10]
    if not segs_raw:
        raise ValueError("need at least one return segment with > 10 observations")
    all_r = np.concatenate(segs_raw)
    scale2 = float(np.mean(all_r * all_r))
    if scale2 <= 0.0:
        return GjrGarchFit(1e-12 * step_s, 0.05, 0.0, 0.90, step_s)

    inv_scale = 1.0 / math.sqrt(scale2)
    segs_r2 = [(s * inv_scale) ** 2 for s in segs_raw]
    segs_nr2 = [(s < 0.0).astype(float) * r2 for s, r2 in zip(segs_raw, segs_r2, strict=True)]
    total_n = float(sum(r2.size for r2 in segs_r2))

    def obj_grad(theta: np.ndarray) -> tuple[float, np.ndarray]:
        omega, alpha, gamma, beta = (
            float(theta[0]),
            float(theta[1]),
            float(theta[2]),
            float(theta[3]),
        )
        if omega <= 1e-10 or beta < 0.0 or beta >= 0.9999:
            return 1e9, np.zeros(4)
        loss = 0.0
        g_om = g_al = g_ga = g_be = 0.0
        for r2, nr2 in zip(segs_r2, segs_nr2, strict=True):
            h0 = 1.0
            r2_prev = r2[:-1]
            nr2_prev = nr2[:-1]
            u = omega + alpha * r2_prev + gamma * nr2_prev
            h_rest, _ = lfilter([1.0], [1.0, -beta], u, zi=[beta * h0])
            h = np.empty(r2.size)
            h[0] = h0
            h[1:] = h_rest
            if np.any(h <= 1e-12) or not np.all(np.isfinite(h)):
                return 1e9, np.zeros(4)
            loss += float(np.sum(np.log(h) + r2 / h))
            dl1 = (1.0 / h[1:]) - (r2[1:] / (h[1:] * h[1:]))
            dh_om, _ = lfilter([1.0], [1.0, -beta], np.ones(r2.size - 1), zi=[0.0])
            dh_al, _ = lfilter([1.0], [1.0, -beta], r2_prev, zi=[0.0])
            dh_ga, _ = lfilter([1.0], [1.0, -beta], nr2_prev, zi=[0.0])
            dh_be, _ = lfilter([1.0], [1.0, -beta], h[:-1], zi=[0.0])
            g_om += float(np.dot(dl1, dh_om))
            g_al += float(np.dot(dl1, dh_al))
            g_ga += float(np.dot(dl1, dh_ga))
            g_be += float(np.dot(dl1, dh_be))
        return loss / total_n, np.array([g_om, g_al, g_ga, g_be]) / total_n

    constraints = [
        {
            "type": "ineq",
            "fun": lambda th: th[1] + th[2],
            "jac": lambda _: np.array([0.0, 1.0, 1.0, 0.0]),
        },
        {
            "type": "ineq",
            "fun": lambda th: max_persistence - (th[1] + 0.5 * th[2] + th[3]),
            "jac": lambda _: np.array([0.0, -1.0, -0.5, -1.0]),
        },
    ]
    bounds = [(1e-6, 2.0), (0.0, 0.99), (-0.99, 0.99), (0.0, 0.999)]
    best = None
    for init in (
        np.array([0.02, 0.06, 0.02, 0.90]),
        np.array([0.05, 0.10, 0.00, 0.85]),
        np.array([0.01, 0.04, 0.04, 0.92]),
    ):
        res = minimize(
            obj_grad,
            init,
            jac=True,
            method="SLSQP",
            bounds=bounds,
            constraints=constraints,
            options={"ftol": 1e-9, "maxiter": 250},
        )
        if best is None or res.fun < best.fun:
            best = res

    om, al, ga, be = (float(v) for v in best.x)
    # Enforce tiny numerical safety margins after SLSQP tolerance
    al = max(al, 0.0)
    be = max(be, 0.0)
    if al + ga < 0.0:
        ga = -al
    pers = al + 0.5 * ga + be
    if pers > max_persistence:
        scale_p = max_persistence / pers
        al *= scale_p
        ga *= scale_p
        be *= scale_p
    om = max(om, 1e-6)
    return GjrGarchFit(omega=om * scale2, alpha=al, gamma=ga, beta=be, step_s=step_s)


def gjr_garch_horizon_var(
    h_next: np.ndarray, fit: GjrGarchFit, horizon_s: int
) -> np.ndarray:
    """Average per-second variance forecast over ``horizon_s`` given 1-step ``h_next``.

    With ``M = max(1, horizon_s // fit.step_s)``, persistence ``phi = alpha + 0.5*gamma + beta``,
    and unconditional step variance ``h_bar = omega / (1 - phi)``:
        ``(1 / step_s) * (h_bar + ((1 - phi^M) / (M * (1 - phi))) * (h_next - h_bar))``.
    """
    m_steps = max(1, horizon_s // fit.step_s)
    phi = fit.persistence
    h_bar = fit.unconditional_var_step
    mult = (1.0 - phi**m_steps) / (m_steps * (1.0 - phi)) if abs(1.0 - phi) > 1e-8 else 1.0
    return (h_bar + mult * (np.asarray(h_next, float) - h_bar)) / float(fit.step_s)


def gjr_garch_forecast_at_times(
    x: np.ndarray,
    ts: np.ndarray,
    fit: GjrGarchFit,
    forecast_times: np.ndarray,
    horizon_s: int,
    *,
    scale_factors: np.ndarray | None = None,
) -> np.ndarray:
    """Roll a fitted GJR-GARCH causally on ``x`` and forecast at ``forecast_times``.

    Strictly causal: at each ``t_fc``, uses only completed ``step_s``-second bars with
    end timestamp ``<= t_fc``.
    """
    step = fit.step_s
    r = np.log(x[step::step] / x[:-step:step])
    t_end = ts[step::step]
    if scale_factors is not None:
        sf = np.asarray(scale_factors, float)
        # Scale by seasonal factor at bar midpoint
        mid_idx = np.clip(np.arange(step, x.size, step) - step // 2, 0, sf.size - 1)
        r = r / np.sqrt(np.maximum(sf[mid_idx], 1e-12))
    h_next = gjr_garch_filter(r, fit.omega, fit.alpha, fit.gamma, fit.beta,
                              fit.unconditional_var_step)
    # h_next[k] = E[r[k]^2 | F_{k-1}] uses returns up to k-1 (ending at t_end[k-1]).
    # Also compute the forecast after the final bar r[-1] for timestamps >= t_end[-1].
    last_r = r[-1]
    h_after_last = (
        fit.omega
        + (fit.alpha + fit.gamma * (1.0 if last_r < 0.0 else 0.0)) * (last_r * last_r)
        + fit.beta * h_next[-1]
    )
    h_all = np.append(h_next, h_after_last)
    v_avg = gjr_garch_horizon_var(h_all, fit, horizon_s)
    k = np.searchsorted(t_end, forecast_times, side="right")
    k = np.clip(k, 0, v_avg.size - 1)
    return v_avg[k]


# ---- Diurnal & Calendar Seasonality ------------------------------------------------------


@dataclass(frozen=True)
class SeasonalityFit:
    kind: str                  # "fourier" | "block4h"
    coef: tuple[float, ...]
    order: int                 # Fourier harmonic order (unused for block4h)
    include_weekend: bool
    weekend_mean: float
    diurnal_norm: float        # 24h mean of exp(diurnal_part) so E[s(hour)] = 1


def _utc_hour_and_weekend(ts: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Fractional UTC hour in [0, 24) and weekend indicator (Sat=5, Sun=6)."""
    ts_i = np.asarray(ts, dtype=np.int64)
    hours = (ts_i % 86400) / 3600.0
    dow = ((ts_i // 86400) + 3) % 7  # 1970-01-01 was Thursday (3)
    return hours, (dow >= 5).astype(float)


def fourier_basis(hours: np.ndarray, order: int = 2) -> np.ndarray:
    """Flexible Fourier Form basis ``[cos(2pi*k*h/24), sin(2pi*k*h/24)]`` for k=1..order."""
    h = np.asarray(hours, float)
    cols = []
    for k in range(1, order + 1):
        ang = 2.0 * math.pi * k * h / 24.0
        cols.append(np.cos(ang))
        cols.append(np.sin(ang))
    return np.column_stack(cols)


def _seasonality_design(
    hours: np.ndarray,
    *,
    kind: str,
    order: int,
    weekend: np.ndarray | None = None,
    weekend_mean: float = 0.0,
) -> np.ndarray:
    if kind == "fourier":
        X = fourier_basis(hours, order=order)
    elif kind == "block4h":
        blk = np.floor(hours / 4.0).astype(int) % 6
        # 5 contrasts against block 0 (00-04 UTC)
        X = np.column_stack([(blk == b).astype(float) for b in range(1, 6)])
    else:
        raise ValueError(f"unknown seasonality kind: {kind}")
    if weekend is not None:
        X = np.column_stack([X, np.asarray(weekend, float) - weekend_mean])
    return X


def fit_seasonality(
    ts: np.ndarray,
    rv_obs: np.ndarray,
    *,
    kind: str = "fourier",
    order: int = 2,
    include_weekend: bool = False,
    ridge: float = 1e-2,
) -> SeasonalityFit:
    """Fit multiplicative diurnal (+ optional weekend) variance seasonality by convex QLIKE.

    Normalized so the 24-hour average of the diurnal component equals 1.0.
    """
    hours, wknd = _utc_hour_and_weekend(ts)
    wknd_mean = float(np.mean(wknd)) if include_weekend else 0.0
    X = _seasonality_design(
        hours,
        kind=kind,
        order=order,
        weekend=wknd if include_weekend else None,
        weekend_mean=wknd_mean,
    )
    w = _fit_log_qlike_design(X, rv_obs, ridge=ridge)
    coef = w[1:]
    # Normalize diurnal part over a uniform 24h grid
    grid24 = np.linspace(0.0, 24.0, 240, endpoint=False)
    n_diurnal = 2 * order if kind == "fourier" else 5
    X_grid = _seasonality_design(grid24, kind=kind, order=order)
    diurnal_norm = float(np.mean(np.exp(X_grid @ coef[:n_diurnal])))
    return SeasonalityFit(
        kind=kind,
        coef=tuple(float(v) for v in coef),
        order=order,
        include_weekend=include_weekend,
        weekend_mean=wknd_mean,
        diurnal_norm=diurnal_norm,
    )


def eval_seasonality(ts: np.ndarray, fit: SeasonalityFit) -> np.ndarray:
    """Evaluate multiplicative variance seasonality factor ``s(t)`` at timestamps ``ts``."""
    hours, wknd = _utc_hour_and_weekend(ts)
    X = _seasonality_design(
        hours,
        kind=fit.kind,
        order=fit.order,
        weekend=wknd if fit.include_weekend else None,
        weekend_mean=fit.weekend_mean,
    )
    return np.exp(X @ np.asarray(fit.coef, float)) / fit.diurnal_norm


def window_seasonality(
    window_starts: np.ndarray, horizon_s: int, fit: SeasonalityFit, *, n_quad: int = 5
) -> np.ndarray:
    """Average seasonal variance multiplier over each window ``[t, t + horizon_s]``."""
    offsets = np.linspace(0.5 / n_quad, 1.0 - 0.5 / n_quad, n_quad) * float(horizon_s)
    acc = np.zeros(window_starts.size, dtype=float)
    for off in offsets:
        acc += eval_seasonality(window_starts + off, fit)
    return acc / float(n_quad)


# ---- Long-run / Implied-Vol Prior Shrinkage ----------------------------------------------


@dataclass(frozen=True)
class PriorShrinkFit:
    lam: float           # weight on the prior in [0, 1]
    scale: float         # multiplicative QLIKE calibration factor
    mode: str            # "linear" | "geometric"
    prior_var: float     # fallback constant prior (s^-1)


def fit_prior_shrink(
    v_base: np.ndarray,
    y: np.ndarray,
    *,
    v_prior: np.ndarray | float | None = None,
    mode: str = "linear",
    floor: float = 1e-14,
) -> PriorShrinkFit:
    """Fit shrinkage weight ``lam`` blending ``v_base`` with a slow/implied prior by QLIKE."""
    vb = np.maximum(np.asarray(v_base, float), floor)
    yv = np.maximum(np.asarray(y, float), 0.0)
    ok = np.isfinite(vb) & np.isfinite(yv)
    vb, yv = vb[ok], yv[ok]
    default_prior = max(float(np.mean(yv)), floor)
    if v_prior is None:
        vp = np.full_like(vb, default_prior)
    elif np.ndim(v_prior) == 0:
        vp = np.full_like(vb, max(float(v_prior), floor))
    else:
        vp = np.maximum(np.asarray(v_prior, float)[ok], floor)

    def obj(params: np.ndarray) -> float:
        lam, log_sc = float(params[0]), float(params[1])
        sc = math.exp(log_sc)
        if mode == "linear":
            vh = sc * ((1.0 - lam) * vb + lam * vp)
        elif mode == "geometric":
            vh = sc * np.exp((1.0 - lam) * np.log(vb) + lam * np.log(vp))
        else:
            raise ValueError(f"unknown shrinkage mode: {mode}")
        return float(np.mean(qlike_canonical(vh, yv, floor=floor)))

    res = minimize(obj, np.array([0.1, 0.0]), method="L-BFGS-B",
                   bounds=[(0.0, 0.99), (-2.0, 2.0)])
    return PriorShrinkFit(
        lam=float(res.x[0]),
        scale=float(math.exp(res.x[1])),
        mode=mode,
        prior_var=default_prior,
    )


def apply_prior_shrink(
    v_base: np.ndarray,
    fit: PriorShrinkFit,
    *,
    v_prior: np.ndarray | float | None = None,
    implied_vol_annual: float | np.ndarray | None = None,
    floor: float = 1e-14,
) -> np.ndarray:
    """Blend ``v_base`` with ``v_prior`` or an annualized implied vol (e.g. Deribit DVOL)."""
    vb = np.maximum(np.asarray(v_base, float), floor)
    if implied_vol_annual is not None:
        vp = np.maximum(annual_vol_to_var_per_s(implied_vol_annual), floor)
    elif v_prior is not None:
        vp = np.maximum(np.asarray(v_prior, float), floor)
    else:
        vp = fit.prior_var
    if fit.mode == "linear":
        return fit.scale * ((1.0 - fit.lam) * vb + fit.lam * vp)
    if fit.mode == "geometric":
        return fit.scale * np.exp((1.0 - fit.lam) * np.log(vb) + fit.lam * np.log(vp))
    raise ValueError(f"unknown shrinkage mode: {fit.mode}")


# ---- Data Loading ------------------------------------------------------------------------


def load_settlement_series(
    data_root: Path, asset: str = "btc"
) -> tuple[int, np.ndarray, np.ndarray]:
    """Load cached 1 s official 60-print settlement averages and reconstruct 1 s prints.

    Returns ``(t0, avg, x)`` where ``avg[i]`` is the official rolling 60-print average at
    epoch second ``t0 + i`` and ``x[i]`` is the reconstructed 1 s index print.
    """
    files = sorted((Path(data_root) / "us" / "asset_prices" / asset).glob("*.parquet"))
    if not files:
        raise FileNotFoundError(f"no settlement series under {data_root}/us/asset_prices/{asset}")
    df = pl.concat([pl.read_parquet(f) for f in files]).unique("t").sort("t")
    t = df["t"].to_numpy()
    if np.any(np.diff(t) != 1):
        raise ValueError("settlement series has timestamp gaps")
    avg = df["close"].to_numpy().astype(float)
    x = reconstruct(avg)
    return int(t[0]), avg, x


def load_live_1s_run(
    data_root: Path,
    table: str = "brti_proxy_ws",
    day: str = "2026-12-06",
) -> tuple[np.ndarray, np.ndarray]:
    """Load the longest contiguous 1 s run from ``brti_proxy_ws``, ``brti_nowcast_ws``,
    or ``brti_reference`` for live-stream consistency validation."""
    base = Path(data_root) / "index" / "btc-usd" / table
    if table == "brti_reference":
        files = sorted(base.glob("*.parquet"))
        df = pl.concat([pl.read_parquet(f) for f in files]).unique("ts").sort("ts")
        ts = df["ts"].to_numpy().astype(np.int64)
        vals = df["brti"].to_numpy().astype(float)
    else:
        files = sorted((base / f"date={day}").glob("*.parquet"))
        if not files:
            raise FileNotFoundError(f"no files in {base}/date={day}")
        col = "value" if table == "brti_proxy_ws" else "nowcast"
        df = (
            pl.concat([pl.read_parquet(f).select("calc_ms", col) for f in files])
            .sort("calc_ms")
            .drop_nulls(col)
        )
        ms = df["calc_ms"].to_numpy()
        raw_v = df[col].to_numpy().astype(float)
        if table == "brti_proxy_ws":
            sec = np.round(ms / 1000.0).astype(np.int64)
            near = np.abs(ms - sec * 1000) <= 50
            d1 = (
                pl.DataFrame({"t": sec[near], "v": raw_v[near]})
                .group_by("t")
                .agg(pl.col("v").first())
                .sort("t")
            )
        else:
            sec = (ms // 1000).astype(np.int64)
            d1 = (
                pl.DataFrame({"t": sec, "v": raw_v})
                .group_by("t")
                .agg(pl.col("v").last())
                .sort("t")
            )
        ts = d1["t"].to_numpy().astype(np.int64)
        vals = d1["v"].to_numpy().astype(float)

    breaks = np.where(np.diff(ts) != 1)[0] + 1
    runs = np.split(np.arange(ts.size), breaks)
    best = max(runs, key=len)
    return ts[best], vals[best]


# ---- Clustered Bootstrap & Evaluation Harness --------------------------------------------


def clustered_bootstrap_ci(
    diff: np.ndarray,
    clusters: np.ndarray,
    *,
    base_loss: np.ndarray | None = None,
    reps: int = 2000,
    seed: int = 7,
) -> dict[str, float]:
    """Clustered percentile bootstrap 95% CI for mean loss reduction and % improvement.

    When ``base_loss`` is given, bootstraps the exact ratio
    ``100 * sum(diff) / sum(base_loss)`` across clusters.
    """
    d = np.asarray(diff, float)
    c = np.asarray(clusters)
    uniq = np.unique(c)
    n_c = uniq.size
    c_sums = np.array([float(np.sum(d[c == u])) for u in uniq])
    c_cnts = np.array([float(np.sum(c == u)) for u in uniq])
    point_d = float(np.sum(c_sums) / np.sum(c_cnts))

    rng = np.random.default_rng(seed)
    picks = rng.integers(0, n_c, size=(reps, n_c))
    boot_cnt = np.sum(c_cnts[picks], axis=1)
    boot_d = np.sum(c_sums[picks], axis=1) / boot_cnt
    d_lo, d_hi = (float(v) for v in np.percentile(boot_d, [2.5, 97.5]))

    out = {
        "delta": point_d,
        "delta_lo": d_lo,
        "delta_hi": d_hi,
        "n_clusters": float(n_c),
    }
    if base_loss is not None:
        b = np.asarray(base_loss, float)
        b_sums = np.array([float(np.sum(b[c == u])) for u in uniq])
        point_pct = 100.0 * float(np.sum(c_sums)) / float(np.sum(b_sums))
        boot_pct = 100.0 * np.sum(c_sums[picks], axis=1) / np.sum(b_sums[picks], axis=1)
        p_lo, p_hi = (float(v) for v in np.percentile(boot_pct, [2.5, 97.5]))
        out.update({"pct": point_pct, "pct_lo": p_lo, "pct_hi": p_hi})
    return out


@dataclass(frozen=True)
class EvalConfig:
    horizons: tuple[int, ...] = DEFAULT_HORIZONS
    n_prints: int = 60
    rv_target_step_s: int = 5
    har_windows_s: tuple[int, ...] = DEFAULT_HAR_WINDOWS
    wf_min_train_days: int = 5
    bootstrap_reps: int = 2000
    seed: int = 7
    e6_threshold_pct: float = 5.0


def build_window_targets(
    t0: int,
    avg: np.ndarray,
    x: np.ndarray,
    horizon_s: int,
    *,
    warmup_s: int = 21660,
    n_prints: int = 60,
    rv_step_s: int = 5,
    skip_first_partial_day: bool = True,
) -> dict[str, np.ndarray]:
    """Construct non-overlapping ``horizon_s``-aligned windows and exact E6 targets.

    Returns dict with:
      - ``win_starts``, ``win_days``, ``idx_open`` (``t - 1``), ``idx_diff`` (``t - 60``)
      - ``y_open``: ``((A[t+H-1] - I[t-1]) / I[t-1])^2 / c_open(H)``
      - ``y_diff``: ``((A[t+H-1] - A[t-1]) / I[t-60])^2 / c_diff(H)``
      - ``y_rv5``: direct ``rv_step_s``-second realized variance over ``(t - 1, t + H - 1]``
    """
    ts = t0 + np.arange(x.size, dtype=np.int64)
    day_idx = ts // 86400
    unique_days = np.unique(day_idx)
    first_t = t0 + warmup_s
    if skip_first_partial_day and unique_days.size > 1:
        first_day_count = int(np.sum(day_idx == unique_days[0]))
        if first_day_count < 86400:
            first_t = max(first_t, int(unique_days[1] * 86400))
    first_t = ((first_t + horizon_s - 1) // horizon_s) * horizon_s
    last_t = int(ts[-1]) - horizon_s + 1
    win_starts = np.arange(first_t, last_t + 1, horizon_s, dtype=np.int64)
    idx_open = win_starts - 1 - t0
    idx_diff = win_starts - n_prints - t0
    idx_close = win_starts + horizon_s - 1 - t0
    win_days = win_starts // 86400

    c_open = averaged_window_var_factor(horizon_s, n_prints, conditional_at_open=True)
    c_diff = averaged_window_var_factor(horizon_s, n_prints, conditional_at_open=False)

    y_open = ((avg[idx_close] - x[idx_open]) / x[idx_open]) ** 2 / c_open
    y_diff = ((avg[idx_close] - avg[idx_open]) / x[idx_diff]) ** 2 / c_diff

    # Vectorized direct rv_step_s realized variance over (t - 1, t + H - 1]
    n_steps = horizon_s // rv_step_s
    step_offsets = np.arange(n_steps + 1, dtype=np.int64) * rv_step_s
    px_grid = x[idx_open[:, None] + step_offsets[None, :]]
    r_grid = np.log(px_grid[:, 1:] / px_grid[:, :-1])
    y_rv5 = np.sum(r_grid * r_grid, axis=1) / float(horizon_s)

    return {
        "win_starts": win_starts,
        "win_days": win_days,
        "idx_open": idx_open,
        "idx_diff": idx_diff,
        "y_open": y_open,
        "y_diff": y_diff,
        "y_rv5": y_rv5,
    }


def _evaluate_horizon_cv(
    t0: int,
    avg: np.ndarray,
    x: np.ndarray,
    horizon_s: int,
    *,
    mode: str,
    cfg: EvalConfig,
    precomp: dict[str, np.ndarray],
) -> dict:
    """Run strict day-blocked CV (``lodo`` or ``walk_forward``) for one horizon."""
    ts = t0 + np.arange(x.size, dtype=np.int64)
    warmup = max(cfg.har_windows_s) + cfg.n_prints
    wt = build_window_targets(
        t0,
        avg,
        x,
        horizon_s,
        warmup_s=warmup,
        n_prints=cfg.n_prints,
        rv_step_s=cfg.rv_target_step_s,
    )
    win_starts = wt["win_starts"]
    win_days = wt["win_days"]
    idx_open = wt["idx_open"]
    idx_diff = wt["idx_diff"]
    y_open, y_diff, y_rv5 = wt["y_open"], wt["y_diff"], wt["y_rv5"]

    udays = np.unique(win_days)
    test_days = udays if mode == "lodo" else udays[cfg.wf_min_train_days :]
    eval_mask = np.isin(win_days, test_days)

    # Non-parametric causal models (no fold training needed)
    preds_open: dict[str, np.ndarray] = {}
    preds_diff: dict[str, np.ndarray] = {}
    for name, series in precomp["static"].items():
        preds_open[name] = series[idx_open]
        preds_diff[name] = series[idx_diff]

    # Clipped live baseline diagnostic ([0.3, 5.0] bp from strategy/live/params.py)
    lo_v, hi_v = (0.3e-4) ** 2, (5.0e-4) ** 2
    preds_open["ewma_5s_hl300_clip"] = np.clip(preds_open["ewma_5s_hl300"], lo_v, hi_v)
    preds_diff["ewma_5s_hl300_clip"] = np.clip(preds_diff["ewma_5s_hl300"], lo_v, hi_v)

    trainable_names = (
        "har5_log_qlike",
        "har5_unit",
        "har5_lin_qlike",
        "har5_log_ols",
        "har10_unit",
        "gjr_10s",
        "gjr_60s",
        "ewma_1s_hl300_seas",
        "ewma_5s_hl300_seas",
        "rv_5s_w1800_seas",
        "har5_unit_seas_f2",
        "har5_unit_seas_f3",
        "har5_unit_seas_blk4h",
        "har5_unit_seas_f2_wknd",
        "gjr_10s_seas_f2",
        "gjr_60s_seas_f2",
        "ewma_5s_hl300_prior",
        "har5_unit_prior",
        "har_gjr_blend",
    )
    for name in trainable_names:
        preds_open[name] = np.full(win_starts.size, np.nan)
        preds_diff[name] = np.full(win_starts.size, np.nan)

    X_har5 = precomp["har5"]
    X_har10 = precomp["har10"]
    rv5_24h = precomp["rv5_24h"]
    r10, t10, d10 = precomp["r10"], precomp["t10"], precomp["d10"]
    r60, t60, d60 = precomp["r60"], precomp["t60"], precomp["d60"]

    # Track diagnostics across folds
    har_unit_weights: list[tuple[float, ...]] = []
    gjr10_fits: list[GjrGarchFit] = []
    gjr60_fits: list[GjrGarchFit] = []
    shrink_lams: list[float] = []

    t_fc_open = win_starts - 1
    t_fc_diff = win_starts - cfg.n_prints

    for d in test_days:
        te = win_days == d
        tr = (win_days != d) if mode == "lodo" else (win_days < d)

        # ---- HAR-RV family (trained on clean y_rv5 for low estimation variance) ----
        fit_h5_free = fit_har(X_har5[idx_open[tr]], y_rv5[tr], windows_s=cfg.har_windows_s,
                              ret_s=5, mode="log_qlike")
        preds_open["har5_log_qlike"][te] = predict_har(X_har5[idx_open[te]], fit_h5_free)
        preds_diff["har5_log_qlike"][te] = predict_har(X_har5[idx_diff[te]], fit_h5_free)

        fit_h5_unit = fit_har(X_har5[idx_open[tr]], y_rv5[tr], windows_s=cfg.har_windows_s,
                              ret_s=5, mode="log_qlike_unit")
        har_unit_weights.append(fit_h5_unit.weights)
        preds_open["har5_unit"][te] = predict_har(X_har5[idx_open[te]], fit_h5_unit)
        preds_diff["har5_unit"][te] = predict_har(X_har5[idx_diff[te]], fit_h5_unit)

        fit_h5_lin = fit_har(X_har5[idx_open[tr]], y_rv5[tr], windows_s=cfg.har_windows_s,
                             ret_s=5, mode="linear_qlike")
        preds_open["har5_lin_qlike"][te] = predict_har(X_har5[idx_open[te]], fit_h5_lin)
        preds_diff["har5_lin_qlike"][te] = predict_har(X_har5[idx_diff[te]], fit_h5_lin)

        fit_h5_ols = fit_har(X_har5[idx_open[tr]], y_rv5[tr], windows_s=cfg.har_windows_s,
                             ret_s=5, mode="log_ols")
        preds_open["har5_log_ols"][te] = predict_har(X_har5[idx_open[te]], fit_h5_ols)
        preds_diff["har5_log_ols"][te] = predict_har(X_har5[idx_diff[te]], fit_h5_ols)

        fit_h10_unit = fit_har(X_har10[idx_open[tr]], y_rv5[tr], windows_s=cfg.har_windows_s,
                               ret_s=10, mode="log_qlike_unit")
        preds_open["har10_unit"][te] = predict_har(X_har10[idx_open[te]], fit_h10_unit)
        preds_diff["har10_unit"][te] = predict_har(X_har10[idx_diff[te]], fit_h10_unit)

        # ---- GJR-GARCH(1,1) on 10 s and 60 s returns ----
        segs10 = [r10[d10 < d], r10[d10 > d]] if mode == "lodo" else [r10[d10 < d]]
        f_g10 = fit_gjr_garch(segs10, step_s=10)
        gjr10_fits.append(f_g10)
        preds_open["gjr_10s"][te] = gjr_garch_forecast_at_times(
            x, ts, f_g10, t_fc_open[te], horizon_s
        )
        preds_diff["gjr_10s"][te] = gjr_garch_forecast_at_times(
            x, ts, f_g10, t_fc_diff[te], horizon_s
        )

        segs60 = [r60[d60 < d], r60[d60 > d]] if mode == "lodo" else [r60[d60 < d]]
        f_g60 = fit_gjr_garch(segs60, step_s=60)
        gjr60_fits.append(f_g60)
        preds_open["gjr_60s"][te] = gjr_garch_forecast_at_times(
            x, ts, f_g60, t_fc_open[te], horizon_s
        )
        preds_diff["gjr_60s"][te] = gjr_garch_forecast_at_times(
            x, ts, f_g60, t_fc_diff[te], horizon_s
        )

        # ---- Seasonality (fit strictly on training days) ----
        t_mid_tr = win_starts[tr] + horizon_s // 2
        seas_f2 = fit_seasonality(t_mid_tr, y_rv5[tr], kind="fourier", order=2, ridge=1e-2)

        # Full-series seasonal multiplier for deseasonalizing base filters
        s_all_f2 = eval_seasonality(ts, seas_f2)
        s_win_te_f2 = window_seasonality(win_starts[te], horizon_s, seas_f2)
        s_win_tr_f2 = window_seasonality(win_starts[tr], horizon_s, seas_f2)

        # Deseasonalized EWMA 1s, EWMA 5s, RV 5s 30m
        ew1_des = ewma_variance(x, 1, 300.0, scale_factors=s_all_f2)
        ew5_des = ewma_variance(x, 5, 300.0, scale_factors=s_all_f2)
        rv1800_des = realized_variance(x, 5, 1800, scale_factors=s_all_f2)
        preds_open["ewma_1s_hl300_seas"][te] = ew1_des[idx_open[te]] * s_win_te_f2
        preds_diff["ewma_1s_hl300_seas"][te] = ew1_des[idx_diff[te]] * s_win_te_f2
        preds_open["ewma_5s_hl300_seas"][te] = ew5_des[idx_open[te]] * s_win_te_f2
        preds_diff["ewma_5s_hl300_seas"][te] = ew5_des[idx_diff[te]] * s_win_te_f2
        preds_open["rv_5s_w1800_seas"][te] = rv1800_des[idx_open[te]] * s_win_te_f2
        preds_diff["rv_5s_w1800_seas"][te] = rv1800_des[idx_diff[te]] * s_win_te_f2

        # Deseasonalized HAR-RV (fit on deseasonalized y_rv5, then multiply by seasonal(window))
        X_har5_des = har_features(
            x, ret_s=5, windows_s=cfg.har_windows_s, scale_factors=s_all_f2
        )
        fit_h5_des = fit_har(
            X_har5_des[idx_open[tr]],
            y_rv5[tr] / s_win_tr_f2,
            windows_s=cfg.har_windows_s,
            ret_s=5,
            mode="log_qlike_unit",
        )
        preds_open["har5_unit_seas_f2"][te] = (
            predict_har(X_har5_des[idx_open[te]], fit_h5_des) * s_win_te_f2
        )
        preds_diff["har5_unit_seas_f2"][te] = (
            predict_har(X_har5_des[idx_diff[te]], fit_h5_des) * s_win_te_f2
        )

        # Residual-stage seasonality variants on HAR (F3, 4h-block, F2+weekend)
        h5_tr_pred = predict_har(X_har5[idx_open[tr]], fit_h5_unit)
        resid_tr = y_rv5[tr] / np.maximum(h5_tr_pred, 1e-14)
        for s_name, s_fit in (
            ("har5_unit_seas_f3", fit_seasonality(t_mid_tr, resid_tr, kind="fourier", order=3)),
            ("har5_unit_seas_blk4h", fit_seasonality(t_mid_tr, resid_tr, kind="block4h")),
            (
                "har5_unit_seas_f2_wknd",
                fit_seasonality(t_mid_tr, resid_tr, kind="fourier", order=2, include_weekend=True),
            ),
        ):
            s_mult = window_seasonality(win_starts[te], horizon_s, s_fit)
            preds_open[s_name][te] = preds_open["har5_unit"][te] * s_mult
            preds_diff[s_name][te] = preds_diff["har5_unit"][te] * s_mult

        # Deseasonalized GJR-GARCH (10s and 60s)
        s10_mid = eval_seasonality(t10 - 5, seas_f2)
        r10_des = r10 / np.sqrt(np.maximum(s10_mid, 1e-12))
        segs10_d = [r10_des[d10 < d], r10_des[d10 > d]] if mode == "lodo" else [r10_des[d10 < d]]
        f_g10_d = fit_gjr_garch(segs10_d, step_s=10)
        preds_open["gjr_10s_seas_f2"][te] = (
            gjr_garch_forecast_at_times(x, ts, f_g10_d, t_fc_open[te], horizon_s,
                                        scale_factors=s_all_f2)
            * s_win_te_f2
        )
        preds_diff["gjr_10s_seas_f2"][te] = (
            gjr_garch_forecast_at_times(x, ts, f_g10_d, t_fc_diff[te], horizon_s,
                                        scale_factors=s_all_f2)
            * s_win_te_f2
        )

        s60_mid = eval_seasonality(t60 - 30, seas_f2)
        r60_des = r60 / np.sqrt(np.maximum(s60_mid, 1e-12))
        segs60_d = [r60_des[d60 < d], r60_des[d60 > d]] if mode == "lodo" else [r60_des[d60 < d]]
        f_g60_d = fit_gjr_garch(segs60_d, step_s=60)
        preds_open["gjr_60s_seas_f2"][te] = (
            gjr_garch_forecast_at_times(x, ts, f_g60_d, t_fc_open[te], horizon_s,
                                        scale_factors=s_all_f2)
            * s_win_te_f2
        )
        preds_diff["gjr_60s_seas_f2"][te] = (
            gjr_garch_forecast_at_times(x, ts, f_g60_d, t_fc_diff[te], horizon_s,
                                        scale_factors=s_all_f2)
            * s_win_te_f2
        )

        # ---- Prior shrinkage (rolling 24h RV prior with fallback to training mean) ----
        tr_mean_v = float(np.mean(y_rv5[tr]))
        prior_open_all = np.where(np.isfinite(rv5_24h[idx_open]), rv5_24h[idx_open], tr_mean_v)
        prior_diff_all = np.where(np.isfinite(rv5_24h[idx_diff]), rv5_24h[idx_diff], tr_mean_v)

        f_sh_ew = fit_prior_shrink(
            preds_open["ewma_5s_hl300"][tr], y_rv5[tr], v_prior=prior_open_all[tr], mode="linear"
        )
        shrink_lams.append(f_sh_ew.lam)
        preds_open["ewma_5s_hl300_prior"][te] = apply_prior_shrink(
            preds_open["ewma_5s_hl300"][te], f_sh_ew, v_prior=prior_open_all[te]
        )
        preds_diff["ewma_5s_hl300_prior"][te] = apply_prior_shrink(
            preds_diff["ewma_5s_hl300"][te], f_sh_ew, v_prior=prior_diff_all[te]
        )

        f_sh_har = fit_prior_shrink(
            h5_tr_pred, y_rv5[tr], v_prior=prior_open_all[tr], mode="geometric"
        )
        preds_open["har5_unit_prior"][te] = apply_prior_shrink(
            preds_open["har5_unit"][te], f_sh_har, v_prior=prior_open_all[te]
        )
        preds_diff["har5_unit_prior"][te] = apply_prior_shrink(
            preds_diff["har5_unit"][te], f_sh_har, v_prior=prior_diff_all[te]
        )

        # ---- Geometric blend of scale-invariant HAR + GJR-10s ----
        preds_open["har_gjr_blend"][te] = np.sqrt(
            preds_open["har5_unit"][te] * preds_open["gjr_10s"][te]
        )
        preds_diff["har_gjr_blend"][te] = np.sqrt(
            preds_diff["har5_unit"][te] * preds_diff["gjr_10s"][te]
        )

    # ---- Score all models against ewma_1s_hl300 (plan baseline) and ewma_5s_hl300 (live) ----
    em = eval_mask
    days_e = win_days[em]
    wins_e = np.arange(int(np.sum(em)))
    yo, yd, yr = y_open[em], y_diff[em], y_rv5[em]

    base1_o_can = qlike_canonical(preds_open["ewma_1s_hl300"][em], yo)
    base1_d_can = qlike_canonical(preds_diff["ewma_1s_hl300"][em], yd)
    base1_r_can = qlike_canonical(preds_open["ewma_1s_hl300"][em], yr)
    base1_o_exc = qlike_excess(preds_open["ewma_1s_hl300"][em], yo)
    base1_d_exc = qlike_excess(preds_diff["ewma_1s_hl300"][em], yd)
    base1_r_exc = qlike_excess(preds_open["ewma_1s_hl300"][em], yr)

    base5_o_can = qlike_canonical(preds_open["ewma_5s_hl300"][em], yo)
    base5_r_can = qlike_canonical(preds_open["ewma_5s_hl300"][em], yr)
    base5_o_exc = qlike_excess(preds_open["ewma_5s_hl300"][em], yo)
    base5_r_exc = qlike_excess(preds_open["ewma_5s_hl300"][em], yr)

    rows = []
    for name in preds_open:
        po = preds_open[name][em]
        pd_ = preds_diff[name][em]
        q_o = qlike_excess(po, yo)
        q_d = qlike_excess(pd_, yd)
        q_r = qlike_excess(po, yr)

        d1_o = base1_o_can - qlike_canonical(po, yo)
        d1_d = base1_d_can - qlike_canonical(pd_, yd)
        d1_r = base1_r_can - qlike_canonical(po, yr)
        d5_o = base5_o_can - qlike_canonical(po, yo)
        d5_r = base5_r_can - qlike_canonical(po, yr)

        ci_day_o = clustered_bootstrap_ci(
            d1_o, days_e, base_loss=base1_o_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )
        ci_win_o = clustered_bootstrap_ci(
            d1_o, wins_e, base_loss=base1_o_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )
        ci_day_d = clustered_bootstrap_ci(
            d1_d, days_e, base_loss=base1_d_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )
        ci_day_r = clustered_bootstrap_ci(
            d1_r, days_e, base_loss=base1_r_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )
        ci_day_o5 = clustered_bootstrap_ci(
            d5_o, days_e, base_loss=base5_o_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )
        ci_day_r5 = clustered_bootstrap_ci(
            d5_r, days_e, base_loss=base5_r_exc, reps=cfg.bootstrap_reps, seed=cfg.seed
        )

        # Reducible QLIKE improvement above the chi^2_1 oracle floor
        red_base_o = float(np.mean(base1_o_exc)) - CHI2_1_QLIKE_FLOOR
        red_pct_o = 100.0 * ci_day_o["delta"] / red_base_o if red_base_o > 0 else float("nan")
        red_base_d = float(np.mean(base1_d_exc)) - CHI2_1_QLIKE_FLOOR
        red_pct_d = 100.0 * ci_day_d["delta"] / red_base_d if red_base_d > 0 else float("nan")

        days_won_o = sum(float(np.mean(d1_o[days_e == u])) > 0.0 for u in test_days)
        days_won_r = sum(float(np.mean(d1_r[days_e == u])) > 0.0 for u in test_days)

        rows.append(
            {
                "model": name,
                "qlike_open": float(np.mean(q_o)),
                "qlike_diff": float(np.mean(q_d)),
                "qlike_rv5": float(np.mean(q_r)),
                "dql_open": ci_day_o["delta"],
                "pct_open": ci_day_o["pct"],
                "pct_open_day_lo": ci_day_o["pct_lo"],
                "pct_open_day_hi": ci_day_o["pct_hi"],
                "pct_open_win_lo": ci_win_o["pct_lo"],
                "pct_open_win_hi": ci_win_o["pct_hi"],
                "red_pct_open": red_pct_o,
                "dql_diff": ci_day_d["delta"],
                "pct_diff": ci_day_d["pct"],
                "pct_diff_day_lo": ci_day_d["pct_lo"],
                "pct_diff_day_hi": ci_day_d["pct_hi"],
                "red_pct_diff": red_pct_d,
                "dql_rv5": ci_day_r["delta"],
                "pct_rv5": ci_day_r["pct"],
                "pct_rv5_day_lo": ci_day_r["pct_lo"],
                "pct_rv5_day_hi": ci_day_r["pct_hi"],
                "pct_open_vs_ewma5": ci_day_o5["pct"],
                "pct_open_vs_ewma5_lo": ci_day_o5["pct_lo"],
                "pct_open_vs_ewma5_hi": ci_day_o5["pct_hi"],
                "pct_rv5_vs_ewma5": ci_day_r5["pct"],
                "days_won_open": int(days_won_o),
                "days_won_rv5": int(days_won_r),
                "n_days": int(test_days.size),
                "mean_ratio_open": float(np.mean(yo / np.maximum(po, 1e-16))),
                "mean_ratio_rv5": float(np.mean(yr / np.maximum(po, 1e-16))),
            }
        )

    return {
        "horizon_s": horizon_s,
        "mode": mode,
        "n_windows": int(np.sum(em)),
        "n_days": int(test_days.size),
        "c_open": averaged_window_var_factor(horizon_s, cfg.n_prints, conditional_at_open=True),
        "c_diff": averaged_window_var_factor(horizon_s, cfg.n_prints, conditional_at_open=False),
        "mean_sigma_open_bp": float(var_per_s_to_bp(np.mean(yo))),
        "mean_sigma_diff_bp": float(var_per_s_to_bp(np.mean(yd))),
        "mean_sigma_rv5_bp": float(var_per_s_to_bp(np.mean(yr))),
        "har_unit_mean_weights": [float(v) for v in np.mean(har_unit_weights, axis=0)],
        "gjr10_mean_params": {
            "omega_per_s": float(np.mean([f.omega / f.step_s for f in gjr10_fits])),
            "alpha": float(np.mean([f.alpha for f in gjr10_fits])),
            "gamma": float(np.mean([f.gamma for f in gjr10_fits])),
            "beta": float(np.mean([f.beta for f in gjr10_fits])),
            "persistence": float(np.mean([f.persistence for f in gjr10_fits])),
        },
        "gjr60_mean_params": {
            "omega_per_s": float(np.mean([f.omega / f.step_s for f in gjr60_fits])),
            "alpha": float(np.mean([f.alpha for f in gjr60_fits])),
            "gamma": float(np.mean([f.gamma for f in gjr60_fits])),
            "beta": float(np.mean([f.beta for f in gjr60_fits])),
            "persistence": float(np.mean([f.persistence for f in gjr60_fits])),
        },
        "ewma5_prior_mean_lam": float(np.mean(shrink_lams)),
        "results": rows,
    }


def _precompute_series(t0: int, x: np.ndarray, cfg: EvalConfig) -> dict:
    ts = t0 + np.arange(x.size, dtype=np.int64)
    static: dict[str, np.ndarray] = {}
    for ret_s in (1, 5, 10):
        for hl in (60.0, 300.0, 900.0):
            static[f"ewma_{ret_s}s_hl{int(hl)}"] = ewma_variance(x, ret_s=ret_s, halflife_s=hl)
    for ret_s in (5, 10):
        for win in (300, 900, 1800, 3600):
            static[f"rv_{ret_s}s_w{win}"] = realized_variance(x, ret_s=ret_s, window_s=win)
    r10 = np.log(x[10::10] / x[:-10:10])
    t10 = ts[10::10]
    r60 = np.log(x[60::60] / x[:-60:60])
    t60 = ts[60::60]
    return {
        "static": static,
        "har5": har_features(x, ret_s=5, windows_s=cfg.har_windows_s),
        "har10": har_features(x, ret_s=10, windows_s=cfg.har_windows_s),
        "rv5_24h": realized_variance(x, ret_s=5, window_s=86400),
        "r10": r10,
        "t10": t10,
        "d10": t10 // 86400,
        "r60": r60,
        "t60": t60,
        "d60": t60 // 86400,
    }


def evaluate_models(
    t0: int,
    avg: np.ndarray,
    x: np.ndarray,
    cfg: EvalConfig | None = None,
    *,
    modes: tuple[str, ...] = ("lodo", "walk_forward"),
) -> dict:
    """Run the full E6 benchmark across horizons and validation modes."""
    cfg = cfg or EvalConfig()
    precomp = _precompute_series(t0, x, cfg)
    ts = t0 + np.arange(x.size, dtype=np.int64)
    r5 = np.log(x[5::5] / x[:-5:5])
    hrs5 = (ts[5::5] % 86400) // 3600
    v5_mean = float(np.mean(r5 * r5 / 5.0))
    hourly_rel_var = [
        float(np.mean(r5[hrs5 == h] ** 2 / 5.0) / v5_mean) for h in range(24)
    ]
    _, wknd5 = _utc_hour_and_weekend(ts[5::5])
    wkdy_sig = float(var_per_s_to_bp(np.mean(r5[wknd5 == 0] ** 2 / 5.0)))
    wknd_sig = float(var_per_s_to_bp(np.mean(r5[wknd5 == 1] ** 2 / 5.0)))

    runs: dict[str, dict[int, dict]] = {}
    for mode in modes:
        runs[mode] = {}
        for h in cfg.horizons:
            runs[mode][h] = _evaluate_horizon_cv(t0, avg, x, h, mode=mode, cfg=cfg,
                                                 precomp=precomp)

    return {
        "n_seconds": int(x.size),
        "start_utc": dt.datetime.fromtimestamp(int(ts[0]), dt.UTC).isoformat(),
        "end_utc": dt.datetime.fromtimestamp(int(ts[-1]), dt.UTC).isoformat(),
        "hourly_rel_var": hourly_rel_var,
        "weekday_sigma_bp": wkdy_sig,
        "weekend_sigma_bp": wknd_sig,
        "runs": runs,
    }


def evaluate_live_consistency(
    data_root: Path,
    t0: int,
    avg: np.ndarray,
    x: np.ndarray,
    *,
    horizon_s: int = 300,
    cfg: EvalConfig | None = None,
) -> dict:
    """Fit top models strictly on the 15-day historical series and score on Dec 6 live streams.

    Because the Dec 6 ``brti_proxy_ws`` and ``brti_nowcast_ws`` contiguous runs start at
    22:09 UTC (after ``asset_prices/btc`` ends at 21:59:59 UTC), this is a strictly
    out-of-sample forward test on live streaming feeds.
    """
    cfg = cfg or EvalConfig()
    # Fit HAR-unit (3-component: 1m, 5m, 30m so only 30m warmup needed on 1.8h live stream)
    # and GJR-10s strictly on historical reconstructed series
    live_windows = (60, 300, 1800)
    wt = build_window_targets(
        t0, avg, x, horizon_s, warmup_s=1860, n_prints=cfg.n_prints, rv_step_s=5
    )
    X_hist = har_features(x, ret_s=5, windows_s=live_windows)
    har_fit = fit_har(
        X_hist[wt["idx_open"]], wt["y_rv5"], windows_s=live_windows, ret_s=5, mode="log_qlike_unit"
    )
    r10_hist = np.log(x[10::10] / x[:-10:10])
    gjr_fit = fit_gjr_garch([r10_hist], step_s=10)

    out: dict[str, dict] = {}
    for table, day in (
        ("brti_proxy_ws", "2026-12-06"),
        ("brti_nowcast_ws", "2026-12-06"),
        ("brti_reference", "2026-11-30"),
    ):
        try:
            ts_l, px_l = load_live_1s_run(data_root, table=table, day=day)
        except FileNotFoundError:
            continue
        # Rolling 60-print average on the live stream itself
        cs = np.concatenate(([0.0], np.cumsum(px_l)))
        avg_l = np.full(px_l.size, np.nan)
        avg_l[59:] = (cs[60:] - cs[:-60]) / 60.0

        wt_l = build_window_targets(
            int(ts_l[0]),
            avg_l,
            px_l,
            horizon_s,
            warmup_s=1860,
            n_prints=cfg.n_prints,
            rv_step_s=5,
            skip_first_partial_day=False,
        )
        idx_o = wt_l["idx_open"]
        yo = wt_l["y_open"]
        yr = wt_l["y_rv5"]
        t_fc = wt_l["win_starts"] - 1

        ew1 = ewma_variance(px_l, 1, 300.0)[idx_o]
        ew5 = ewma_variance(px_l, 5, 300.0)[idx_o]
        har_p = predict_har(
            har_features(px_l, ret_s=5, windows_s=live_windows)[idx_o], har_fit
        )
        gjr_p = gjr_garch_forecast_at_times(px_l, ts_l, gjr_fit, t_fc, horizon_s)
        blend_p = np.sqrt(har_p * gjr_p)

        # Step-wise rms sigma ratios (1s vs 5s vs 10s vs 60s)
        step_rms = {}
        for st in (1, 5, 10, 60):
            rr = np.log(px_l[st::st] / px_l[:-st:st])
            step_rms[st] = float(var_per_s_to_bp(np.mean(rr * rr / st)))

        b1_o = qlike_excess(ew1, yo)
        b1_r = qlike_excess(ew1, yr)
        b1_oc = qlike_canonical(ew1, yo)
        b1_rc = qlike_canonical(ew1, yr)
        models_out = {}
        for nm, pv in (
            ("ewma_1s_hl300", ew1),
            ("ewma_5s_hl300", ew5),
            ("har5_unit_30m", har_p),
            ("gjr_10s", gjr_p),
            ("har_gjr_blend", blend_p),
        ):
            do = float(np.mean(b1_oc - qlike_canonical(pv, yo)))
            dr = float(np.mean(b1_rc - qlike_canonical(pv, yr)))
            models_out[nm] = {
                "qlike_open": float(np.mean(qlike_excess(pv, yo))),
                "pct_open": 100.0 * do / float(np.mean(b1_o)),
                "qlike_rv5": float(np.mean(qlike_excess(pv, yr))),
                "pct_rv5": 100.0 * dr / float(np.mean(b1_r)),
                "mean_sigma_bp": float(var_per_s_to_bp(np.mean(pv))),
            }
        out[f"{table}_{day}"] = {
            "n_seconds": int(px_l.size),
            "n_windows": int(yo.size),
            "step_rms_bp": step_rms,
            "realized_rv5_bp": float(var_per_s_to_bp(np.mean(yr))),
            "models": models_out,
        }
    return out
