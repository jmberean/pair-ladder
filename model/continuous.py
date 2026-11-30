"""Continuous-averaging formulas (plan_v2.md Appendix B). Kept as checks on the discrete
model; the discrete model is what runs.

Units: variances in sigma^2 S^2 seconds; L = averaging length; r = time to close.
"""

from __future__ import annotations

import numpy as np
from scipy.stats import norm

SECONDS_PER_YEAR = 365.25 * 86400


def sigma_bp_per_root_s(annual_vol: float) -> float:
    return annual_vol / np.sqrt(SECONDS_PER_YEAR) * 1e4


def var_close_avg(r: float, L: float = 60.0) -> float:
    """Var[A] of the closing average with r seconds to close (F5, F6)."""
    return (r - L + L / 3.0) if r >= L else r**3 / (3.0 * L * L)


def var_d_k_forming(t_to_open: float, window: float, L: float = 60.0) -> float:
    """Var[A - K] while K forms (F10). t_to_open = T0 - t (> 0 before the open)."""
    if t_to_open >= L:
        return L / 3 + (window - L) + L / 3
    u = L - t_to_open
    return (L**3 - u**3) / (3 * L * L) + (window - L) + L / 3


def delta_c_per_bp(r: float, annual_vol: float, z: float = 0.0, L: float = 60.0) -> float:
    """dp/dS in cents per bp near the money (F9). dE[A]/dS = r/L inside the average."""
    sd = sigma_bp_per_root_s(annual_vol) * np.sqrt(var_close_avg(r, L))
    g = 1.0 if r >= L else r / L
    return float(100 * norm.pdf(z) * g / sd)
