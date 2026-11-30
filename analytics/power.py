"""Power calculations for validation gates (review F25, plan Appendix B)."""

from __future__ import annotations

from scipy.stats import norm


def windows_needed(edge: float, contracts_per_window: float, leftovers_per_window: float,
                   alpha: float = 0.05, power: float = 0.8) -> float:
    """n = ((z_{1-a/2} + z_power) x sd / (edge x contracts))^2, sd = 0.5 x leftovers."""
    z = norm.ppf(1 - alpha / 2) + norm.ppf(power)
    return (z * 0.5 * leftovers_per_window / (edge * contracts_per_window)) ** 2
