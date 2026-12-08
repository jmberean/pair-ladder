# ruff: noqa: E501, SIM115, SIM105, B905, F401, F841  (one-off audit script, not lint-clean by design)
"""W7: what the plan's window gates do at the pilot's measured dispersion.

Model: the window-clustered ratio (net P&L per contract) has standard error sigma_w / sqrt(G_fill),
where sigma_w is the cluster sd measured in w7_c_gate_arithmetic.py (17.2 c, settle, per fill window)
and G_fill is the number of windows with a fill (95% of settled windows in the pilot). The estimate
is normal with mean = the true edge mu. The P5 net gate passes when point >= 0.2 and
point - 1.96 SE > -0.1. Kill criterion 8 fires when point < 0 and point - 1.96 SE < -0.1.
Probabilities are exact under this normal model; the pilot's per-window sd is an input, so the
sensitivity to a census-like sd (5.4 c, inferred from the E2 interval in docs/plan_v2.md) is shown too.

Usage: uv run python scripts/audit_r8/w7_c_gate_power_curve.py
"""

from __future__ import annotations

import math

from scipy import stats as sps

Z = sps.norm.ppf(0.975)
FILL_SHARE = 0.951          # pilot: windows with a fill / settled windows (w7_c_power_inputs.py)
SD_LIVE = 17.22             # per-window settle sd, cents per contract (w7_c_gate_arithmetic.py)
SD_CENSUS = 5.4             # implied by E2 BTC 5m +0.26c [+0.10,+0.42] over ~4,320 windows (PLAUSIBLE)
CONTRACTS_PER_FILL_WINDOW = 8.14
HOURS_PER_WINDOW = 5 / 60


def se(sd: float, windows: int) -> float:
    return sd / math.sqrt(windows * FILL_SHARE)


def p_pass(mu: float, s: float) -> float:
    # point >= 0.2 and point > -0.1 + Z*s  (the lower bound rule)
    cut = max(0.2, -0.1 + Z * s)
    return 1 - sps.norm.cdf((cut - mu) / s)


def p_kill8(mu: float, s: float) -> float:
    # point < 0 and point - Z*s < -0.1 ; the second clause is implied by the first when Z*s > 0.1
    cut_hi = min(0.0, -0.1 + Z * s)
    return sps.norm.cdf((cut_hi - mu) / s)


def main() -> None:
    print("windows  fill windows  hours 24/7 (days)  SE(live sd)  SE(census sd)")
    for n in (1000, 3000, 8640, 12660):
        print(f"{n:7d}  {n * FILL_SHARE:12.0f}  {n * HOURS_PER_WINDOW:8.0f} ({n * HOURS_PER_WINDOW / 24:5.1f})"
              f"  {se(SD_LIVE, n):10.3f}  {se(SD_CENSUS, n):10.3f}")
    print("\nP5.net pass probability at 3,000 windows, live sd:")
    s = se(SD_LIVE, 3000)
    for mu in (0.0, 0.2, 0.5, 0.8, 1.0):
        print(f"  true edge {mu:+.1f}c: P(pass) {p_pass(mu, s):.2f}   P(kill 8) {p_kill8(mu, s):.2f}")
    print("\nP5.net pass probability at 3,000 windows, census-like sd:")
    s2 = se(SD_CENSUS, 3000)
    for mu in (0.0, 0.2, 0.5):
        print(f"  true edge {mu:+.1f}c: P(pass) {p_pass(mu, s2):.2f}   P(kill 8) {p_kill8(mu, s2):.2f}")
    print("\nwindows needed for SE 0.153c (LB >= -0.1 at +0.2c), by sd:")
    for sd in (SD_LIVE, SD_CENSUS):
        n = (sd / 0.153) ** 2 / FILL_SHARE
        print(f"  sd {sd:.1f}c: {n:,.0f} windows = {n * HOURS_PER_WINDOW:,.0f} h "
              f"({n * HOURS_PER_WINDOW / 24:.0f} days 24/7)")


if __name__ == "__main__":
    main()
