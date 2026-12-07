"""Index nowcast and basis filter (plan_v2.md section 7.3 & Kill Switch #3 in 7.6).

Model (section 7.3):
    I_hat(t) = I(t_last) + beta * (S(t) - S(t_last)) + b_hat(t)
    e        = I(new print) - I_hat(just before the print)
    s_e      = rolling sd of e

Here I(t) is the 1-second settlement index print (BRTI or full KDE proxy) and S(t) is the
fast constituent-exchange composite (e.g., 20 ms median of exchange mids).

Because I(t) and S(t) track the same underlying BTC-USD price but differ by a slowly
drifting, mean-reverting basis B(t) = I(t) - S(t), the filter models one-print index
changes in relative (price-level-invariant) units with a 3-state online Kalman filter
theta = [beta, kappa, alpha]^T:

    (I_t - I_{t-1}) / I_{t-1} = beta * (S_t - S_{t-1}) / S_{t-1}
                                + alpha - kappa * (I_{t-1} - S_{t-1}) / S_{t-1} + eps_t

so that the predicted basis adjustment at print time is

    b_hat(t) = I(t_last) * scale(dt) * (alpha - kappa * (I(t_last) - S(t_last)) / S(t_last))

where alpha / kappa is the tracked equilibrium basis and kappa in [0, 1] is the per-print
mean-reversion speed. Every prediction uses strictly causal state estimated prior to the
new print.

Kill Switch #3 (sections 7.3 and 7.6):
  - Normal quoting permitted only when |e| < 1 bp on the last 3 prints AND s_e < 0.5 bp.
  - Otherwise widen spread by delta * s_e and disallow late quoting near 50c.
  - If |e| > 2 bp on a print, trigger cancel-all.
"""

from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass

import numpy as np
import polars as pl


@dataclass(frozen=True)
class NowcastParams:
    """Parameters for the Section 7.3 nowcast filter and Kill Switch #3."""

    # Kill Switch #3 thresholds (sections 7.3 & 7.6)
    resid_limit_bp: float = 1.0
    resid_streak: int = 3
    s_e_limit_bp: float = 0.5
    cancel_all_bp: float = 2.0
    s_e_window: int = 60
    s_e_min_obs: int = 10

    # Kalman filter settings (relative units, price-level invariant)
    calibrated: bool = True
    init_beta: float = 1.0
    init_kappa: float = 0.4
    init_alpha: float = 0.0
    beta_bounds: tuple[float, float] = (0.5, 1.5)
    kappa_bounds: tuple[float, float] = (0.0, 1.0)
    init_p_diag: tuple[float, float, float] = (0.05, 0.1, (5e-4) ** 2)
    q_diag: tuple[float, float, float] = (1e-6, 1e-5, 1e-11)
    init_r: float = 1e-8  # (1 bp)^2
    r_ewma_alpha: float = 0.02
    r_floor: float = (0.2e-4) ** 2  # (0.2 bp)^2
    max_gap_s: float = 5.0


@dataclass(frozen=True)
class PrintResidual:
    """Strictly causal prediction and realized residual at one index print."""

    t: float
    index: float
    spot: float | None
    i_hat: float | None
    e_usd: float | None
    e_bp: float | None
    beta: float
    b_hat_usd: float
    b_hat_bp: float
    s_e_bp: float | None


@dataclass(frozen=True)
class KillSwitchStatus:
    """Quote-permission readout per Section 7.3 & Kill Switch #3 (Section 7.6)."""

    ready: bool
    allow_quote: bool
    allow_late_near_50c: bool
    cancel_all: bool
    resid_breach: bool
    s_e_breach: bool
    s_e_bp: float | None
    last_e_bp: float | None
    last_residuals_bp: tuple[float, ...]
    reason: str | None


class IndexNowcaster:
    """Online causal Section 7.3 index nowcaster and basis filter."""

    def __init__(self, params: NowcastParams | None = None) -> None:
        self.params = params or NowcastParams()
        p = self.params
        self._theta = np.array([p.init_beta, p.init_kappa, p.init_alpha], dtype=float)
        self._P = np.diag(np.asarray(p.init_p_diag, dtype=float))
        self._Q = np.diag(np.asarray(p.q_diag, dtype=float))
        self._R = float(p.init_r)

        self.last_print_t: float | None = None
        self.last_print: float | None = None
        self.last_spot_at_print: float | None = None
        self.spot_t: float | None = None
        self.spot: float | None = None

        maxlen = max(p.s_e_window, p.resid_streak)
        self._resid_bp: deque[float] = deque(maxlen=maxlen)
        self._resid_usd: deque[float] = deque(maxlen=maxlen)
        self.n_prints: int = 0
        self.n_updates: int = 0

    @property
    def beta(self) -> float:
        if not self.params.calibrated:
            return 1.0
        lo, hi = self.params.beta_bounds
        return float(np.clip(self._theta[0], lo, hi))

    @property
    def kappa(self) -> float:
        if not self.params.calibrated:
            return 0.0
        lo, hi = self.params.kappa_bounds
        return float(np.clip(self._theta[1], lo, hi))

    @property
    def alpha(self) -> float:
        if not self.params.calibrated:
            return 0.0
        return float(self._theta[2])

    @property
    def mean_basis_bp(self) -> float | None:
        """Implied equilibrium basis (I - S) / S in bp, or None if kappa is ~0."""
        k = self.kappa
        if k < 1e-4:
            return None
        return (self.alpha / k) * 1e4

    def _dt_scale(self, dt_s: float) -> float:
        """Continuous-time AR(1) scaling factor for elapsed time dt_s in [0, 1]."""
        if dt_s <= 0.0:
            return 0.0
        if dt_s >= 1.0:
            return 1.0
        k = self.kappa
        if k <= 1e-6:
            return dt_s
        if k >= 1.0 - 1e-9:
            return 1.0
        return (1.0 - (1.0 - k) ** dt_s) / k

    def b_hat_usd(self, dt_s: float = 1.0) -> float:
        """Predicted basis adjustment b_hat(t) in price units (USD)."""
        if (
            not self.params.calibrated
            or self.last_print is None
            or self.last_spot_at_print is None
            or self.last_spot_at_print <= 0.0
        ):
            return 0.0
        b_prev_rel = (self.last_print - self.last_spot_at_print) / self.last_spot_at_print
        adj_rel = self.alpha - self.kappa * b_prev_rel
        return self.last_print * self._dt_scale(dt_s) * adj_rel

    def predict(self, spot: float | None = None, t: float | None = None) -> float | None:
        """Compute causal I_hat(t) = I(t_last) + beta * (S(t) - S(t_last)) + b_hat(t)."""
        if self.last_print is None:
            return None
        s_now = self.spot if spot is None else spot
        if s_now is None or self.last_spot_at_print is None:
            return self.last_print
        dt_s = 1.0 if t is None or self.last_print_t is None else max(0.0, t - self.last_print_t)
        return (
            self.last_print
            + self.beta * (s_now - self.last_spot_at_print)
            + self.b_hat_usd(dt_s)
        )

    def on_spot(self, t: float, spot: float) -> float | None:
        """Ingest a fast constituent-composite update S(t) and return current I_hat(t)."""
        self.spot_t = t
        self.spot = float(spot)
        return self.predict(spot=self.spot, t=t)

    def on_print(self, t: float, index: float, spot: float | None = None) -> PrintResidual:
        """Ingest a new 1-second index print I(t), scoring residual causally before updating."""
        idx = float(index)
        if spot is not None:
            self.spot = float(spot)
            self.spot_t = t

        beta_used = self.beta
        has_prev = (
            self.last_print is not None
            and self.last_print_t is not None
            and self.last_spot_at_print is not None
            and self.spot is not None
        )
        dt = (t - self.last_print_t) if self.last_print_t is not None else None
        gap_ok = dt is not None and 0.0 < dt <= self.params.max_gap_s

        if has_prev and gap_ok:
            assert self.last_print is not None
            assert self.last_spot_at_print is not None
            assert self.spot is not None
            b_hat_u = self.b_hat_usd(dt_s=min(dt, 1.0))
            b_hat_bp = (b_hat_u / self.last_print) * 1e4
            i_hat = self.last_print + beta_used * (self.spot - self.last_spot_at_print) + b_hat_u
            e_usd = idx - i_hat
            e_bp = (e_usd / idx) * 1e4
            self._resid_usd.append(e_usd)
            self._resid_bp.append(e_bp)

            if self.params.calibrated and self.last_print > 0.0 and self.last_spot_at_print > 0.0:
                self._kalman_update(
                    index_prev=self.last_print,
                    index_cur=idx,
                    spot_prev=self.last_spot_at_print,
                    spot_cur=self.spot,
                )
        else:
            b_hat_u = 0.0
            b_hat_bp = 0.0
            i_hat = None
            e_usd = None
            e_bp = None

        self.last_print_t = t
        self.last_print = idx
        self.last_spot_at_print = self.spot
        self.n_prints += 1

        return PrintResidual(
            t=t,
            index=idx,
            spot=self.spot,
            i_hat=i_hat,
            e_usd=e_usd,
            e_bp=e_bp,
            beta=beta_used,
            b_hat_usd=b_hat_u,
            b_hat_bp=b_hat_bp,
            s_e_bp=self.s_e_bp(),
        )

    def _kalman_update(
        self, *, index_prev: float, index_cur: float, spot_prev: float, spot_cur: float
    ) -> None:
        """Joseph-form 3-state Kalman update on relative index increments."""
        p = self.params
        y = (index_cur - index_prev) / index_prev
        d_s_rel = (spot_cur - spot_prev) / spot_prev
        b_prev_rel = (index_prev - spot_prev) / spot_prev
        h = np.array([d_s_rel, -b_prev_rel, 1.0], dtype=float)

        p_pred = self._P + self._Q
        innov = y - float(h @ self._theta)
        s_innov = float(h @ p_pred @ h) + self._R
        if s_innov <= 0.0 or not math.isfinite(s_innov):
            return
        gain = (p_pred @ h) / s_innov
        self._theta = self._theta + gain * innov
        self._theta[0] = float(np.clip(self._theta[0], *p.beta_bounds))
        self._theta[1] = float(np.clip(self._theta[1], *p.kappa_bounds))

        ikh = np.eye(3) - np.outer(gain, h)
        self._P = ikh @ p_pred @ ikh.T + np.outer(gain, gain) * self._R
        self._R = (1.0 - p.r_ewma_alpha) * self._R + p.r_ewma_alpha * max(
            innov * innov, p.r_floor
        )
        self.n_updates += 1

    def s_e_bp(self) -> float | None:
        """Rolling sample standard deviation of recent residuals in bp."""
        p = self.params
        if len(self._resid_bp) < p.s_e_min_obs:
            return None
        arr = np.asarray(list(self._resid_bp)[-p.s_e_window :], dtype=float)
        return float(arr.std(ddof=1))

    def s_e_usd(self) -> float | None:
        """Rolling sample standard deviation of recent residuals in USD."""
        p = self.params
        if len(self._resid_usd) < p.s_e_min_obs:
            return None
        arr = np.asarray(list(self._resid_usd)[-p.s_e_window :], dtype=float)
        return float(arr.std(ddof=1))

    def last_residuals_bp(self, n: int | None = None) -> tuple[float, ...]:
        k = self.params.resid_streak if n is None else n
        return tuple(list(self._resid_bp)[-k:])

    def status(self) -> KillSwitchStatus:
        """Evaluate Section 7.3 & Kill Switch #3 quote-permission status."""
        p = self.params
        last_r = self.last_residuals_bp(p.resid_streak)
        s_e = self.s_e_bp()
        last_e = last_r[-1] if last_r else None
        ready = len(last_r) >= p.resid_streak and s_e is not None

        cancel_all = last_e is not None and abs(last_e) > p.cancel_all_bp
        resid_breach = len(last_r) >= p.resid_streak and any(
            abs(e) >= p.resid_limit_bp for e in last_r
        )
        s_e_breach = s_e is not None and s_e >= p.s_e_limit_bp

        allow_quote = ready and not cancel_all and not resid_breach and not s_e_breach
        reasons: list[str] = []
        if not ready:
            reasons.append(f"warming up ({len(self._resid_bp)}/{p.s_e_min_obs})")
        if cancel_all and last_e is not None:
            reasons.append(f"cancel-all: |e|={abs(last_e):.2f} bp > {p.cancel_all_bp:.1f} bp")
        if resid_breach:
            reasons.append(f"|e| >= {p.resid_limit_bp:.1f} bp in last {p.resid_streak} prints")
        if s_e_breach and s_e is not None:
            reasons.append(f"s_e={s_e:.3f} bp >= {p.s_e_limit_bp:.2f} bp")

        return KillSwitchStatus(
            ready=ready,
            allow_quote=allow_quote,
            allow_late_near_50c=allow_quote,
            cancel_all=cancel_all,
            resid_breach=resid_breach,
            s_e_breach=s_e_breach,
            s_e_bp=s_e,
            last_e_bp=last_e,
            last_residuals_bp=last_r,
            reason="; ".join(reasons) if reasons else None,
        )


@dataclass(frozen=True)
class NowcastEvalSummary:
    """Summary statistics for one causal nowcast method."""

    name: str
    n: int
    warmup: int
    bias_bp: float
    sd_bp: float
    rmse_bp: float
    mae_bp: float
    p95_abs_bp: float
    p99_abs_bp: float
    max_abs_bp: float
    bias_usd: float
    sd_usd: float
    mae_usd: float
    s_e_median_bp: float
    s_e_p95_bp: float
    ks3_trigger_pct: float
    ks3_se_breach_pct: float
    ks3_resid_breach_pct: float
    ks3_cancel_all_pct: float
    passes_e5_1bp: bool
    passes_b4_05bp: bool


@dataclass(frozen=True)
class NowcastComparison:
    """Apples-to-apples causal comparison of raw spot, uncalibrated, and calibrated nowcast."""

    raw_spot: NowcastEvalSummary
    uncalibrated: NowcastEvalSummary
    calibrated: NowcastEvalSummary
    residuals_df: pl.DataFrame


def _summarize_series(
    name: str,
    e_bp: np.ndarray,
    e_usd: np.ndarray,
    params: NowcastParams,
    warmup: int,
) -> NowcastEvalSummary:
    valid = np.isfinite(e_bp)
    idx = np.flatnonzero(valid)
    if idx.size <= warmup + 1:
        raise ValueError(f"need more than {warmup + 1} valid prints, got {idx.size}")
    ev = e_bp[idx]
    eu = e_usd[idx]
    w = params.s_e_window
    streak = params.resid_streak

    s_e_list = np.empty(ev.size - warmup, dtype=float)
    r_breach = np.empty(ev.size - warmup, dtype=bool)
    se_breach = np.empty(ev.size - warmup, dtype=bool)
    cancel = np.empty(ev.size - warmup, dtype=bool)

    for j, i in enumerate(range(warmup, ev.size)):
        win = ev[max(0, i - w + 1) : i + 1]
        se = float(win.std(ddof=1)) if win.size >= 2 else float("nan")
        s_e_list[j] = se
        recent = ev[max(0, i - streak + 1) : i + 1]
        r_breach[j] = bool(np.any(np.abs(recent) >= params.resid_limit_bp))
        se_breach[j] = bool(se >= params.s_e_limit_bp)
        cancel[j] = bool(abs(ev[i]) > params.cancel_all_bp)

    post_bp = ev[warmup:]
    post_usd = eu[warmup:]
    abs_bp = np.abs(post_bp)
    ks3_any = r_breach | se_breach | cancel
    sd_bp = float(post_bp.std(ddof=1))

    return NowcastEvalSummary(
        name=name,
        n=int(post_bp.size),
        warmup=warmup,
        bias_bp=float(post_bp.mean()),
        sd_bp=sd_bp,
        rmse_bp=float(np.sqrt(np.mean(post_bp**2))),
        mae_bp=float(abs_bp.mean()),
        p95_abs_bp=float(np.percentile(abs_bp, 95)),
        p99_abs_bp=float(np.percentile(abs_bp, 99)),
        max_abs_bp=float(abs_bp.max()),
        bias_usd=float(post_usd.mean()),
        sd_usd=float(post_usd.std(ddof=1)),
        mae_usd=float(np.abs(post_usd).mean()),
        s_e_median_bp=float(np.nanmedian(s_e_list)),
        s_e_p95_bp=float(np.nanpercentile(s_e_list, 95)),
        ks3_trigger_pct=float(100.0 * ks3_any.mean()),
        ks3_se_breach_pct=float(100.0 * se_breach.mean()),
        ks3_resid_breach_pct=float(100.0 * r_breach.mean()),
        ks3_cancel_all_pct=float(100.0 * cancel.mean()),
        passes_e5_1bp=sd_bp <= 1.0,
        passes_b4_05bp=sd_bp <= 0.5,
    )


def evaluate_nowcast(
    ts: np.ndarray,
    index: np.ndarray,
    spot: np.ndarray,
    *,
    params: NowcastParams | None = None,
    warmup: int = 60,
) -> NowcastComparison:
    """Evaluate raw spot, uncalibrated incremental, and calibrated Kalman nowcast strictly causally.

    Args:
        ts: Monotonically increasing print timestamps in seconds.
        index: Realized 1-second index prints I(t).
        spot: Causal constituent-exchange composite S(t-) observed just before each print.
        params: Optional filter and Kill Switch #3 parameters.
        warmup: Leading valid residuals excluded from summary metrics.
    """
    t_arr = np.asarray(ts, dtype=float)
    i_arr = np.asarray(index, dtype=float)
    s_arr = np.asarray(spot, dtype=float)
    if not (t_arr.size == i_arr.size == s_arr.size):
        raise ValueError("ts, index, and spot must have the same length")
    n = t_arr.size
    if n < warmup + 5:
        raise ValueError(f"series too short (n={n}) for warmup={warmup}")

    p_cal = params or NowcastParams(calibrated=True)
    p_uncal = NowcastParams(
        resid_limit_bp=p_cal.resid_limit_bp,
        resid_streak=p_cal.resid_streak,
        s_e_limit_bp=p_cal.s_e_limit_bp,
        cancel_all_bp=p_cal.cancel_all_bp,
        s_e_window=p_cal.s_e_window,
        s_e_min_obs=p_cal.s_e_min_obs,
        calibrated=False,
        max_gap_s=p_cal.max_gap_s,
    )

    nc_uncal = IndexNowcaster(p_uncal)
    nc_cal = IndexNowcaster(p_cal)

    e_raw_bp = np.full(n, np.nan)
    e_raw_usd = np.full(n, np.nan)
    e_uncal_bp = np.full(n, np.nan)
    e_uncal_usd = np.full(n, np.nan)
    e_cal_bp = np.full(n, np.nan)
    e_cal_usd = np.full(n, np.nan)
    s_e_cal = np.full(n, np.nan)
    betas = np.full(n, np.nan)
    b_hats_bp = np.full(n, np.nan)
    ks3_trig = np.zeros(n, dtype=bool)
    ks3_cancel = np.zeros(n, dtype=bool)

    for k in range(n):
        tk, ik, sk = float(t_arr[k]), float(i_arr[k]), float(s_arr[k])
        ru = nc_uncal.on_print(tk, ik, spot=sk)
        rc = nc_cal.on_print(tk, ik, spot=sk)
        st = nc_cal.status()
        if rc.e_bp is not None and ru.e_bp is not None:
            e_raw_usd[k] = ik - sk
            e_raw_bp[k] = (ik - sk) / ik * 1e4
            e_uncal_usd[k] = ru.e_usd
            e_uncal_bp[k] = ru.e_bp
            e_cal_usd[k] = rc.e_usd
            e_cal_bp[k] = rc.e_bp
            s_e_cal[k] = float("nan") if rc.s_e_bp is None else rc.s_e_bp
            betas[k] = rc.beta
            b_hats_bp[k] = rc.b_hat_bp
            ks3_trig[k] = not st.allow_quote
            ks3_cancel[k] = st.cancel_all

    df = pl.DataFrame(
        {
            "ts": t_arr,
            "index": i_arr,
            "spot": s_arr,
            "e_raw_bp": e_raw_bp,
            "e_uncal_bp": e_uncal_bp,
            "e_cal_bp": e_cal_bp,
            "s_e_cal_bp": s_e_cal,
            "beta": betas,
            "b_hat_bp": b_hats_bp,
            "ks3_triggered": ks3_trig,
            "ks3_cancel_all": ks3_cancel,
        }
    )

    return NowcastComparison(
        raw_spot=_summarize_series("raw_spot", e_raw_bp, e_raw_usd, p_cal, warmup),
        uncalibrated=_summarize_series("uncalibrated", e_uncal_bp, e_uncal_usd, p_cal, warmup),
        calibrated=_summarize_series("calibrated", e_cal_bp, e_cal_usd, p_cal, warmup),
        residuals_df=df,
    )
