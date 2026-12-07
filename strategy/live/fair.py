"""Fair value (plan 7.3): the exact discrete-grid model, blended with the market.

Grid alignment comes from E5 (all 5,402 BTC windows, Nov 22 to Dec 6): K is the mean of
the 60 one-second prints ending at windowStart - 1 s, the close the 60 ending at
windowEnd - 1 s, and a tie pays Up.

F_cal is the Normal CDF (the plan's starting point; isotonic calibration not built). The
blend is logit(p) = b1 logit(p_model) + (1 - b1) logit(mid) with b1 = `model_weight`,
fitted by `pl fit-blend` (docs/results/blend_fit_btc5m.md): 0 inside the quoting band,
where the model adds nothing out of sample, so p is the mid there and the model feeds
delta, the no-quote rules and risk.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass

from model.discrete import Grid, fair_value, moments


@dataclass(frozen=True)
class Fair:
    p_model: float
    p: float                  # blended fair value of Up
    delta_c_per_bp: float     # cents of p per bp of the index (model)
    z: float


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def expit(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def blend(p_model: float, mid: float | None, model_weight: float) -> float:
    if mid is None or not 0.0 < mid < 1.0:
        return p_model
    return expit(model_weight * logit(p_model) + (1 - model_weight) * logit(mid))


def fair(now: float, window_start: float, window_end: float, k: float | None,
         prints: Callable[[float], float | None], i_hat: float, sigma: float,
         s_e_bp: float, mid: float | None, model_weight: float) -> Fair:
    """Raises ValueError if a print the grid needs is missing (no quoting on a guess)."""
    m = moments(now=now, close=Grid(last=window_end - 1), open_=Grid(last=window_start - 1),
                k=k, prints=prints, i_hat=i_hat, sigma=sigma, s_e=s_e_bp * 1e-4 * i_hat)
    fv = fair_value(m, i_hat)
    return Fair(fv.p, blend(fv.p, mid, model_weight), fv.delta_c_per_bp, fv.z)
