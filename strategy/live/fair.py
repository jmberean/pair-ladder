"""Fair value (plan 7.3): the exact discrete-grid model, blended with the market.

Grid alignment comes from E5 (all 5,402 BTC windows, Nov 22 to Dec 6): K is the mean of
the 60 one-second prints ending at windowStart - 1 s, the close the 60 ending at
windowEnd - 1 s, and a tie pays Up.

F_cal is the Normal CDF (the plan's starting point; isotonic calibration not built). The
blend is logit(p) = b1 logit(p_model) + (1 - b1) logit(mid) with b1 = `model_weight`,
fitted by `pl fit-blend` (docs/results/blend_fit_btc5m.md): 0 inside the quoting band,
where the model adds nothing out of sample, so p is the mid there and the model feeds
delta, the no-quote rules and risk.

Between book frames (audit B5): with `model_weight == 0` the quoter centers on the venue
mid, shifted by the model's z change since that book frame (`spot_propagated_mid`), so
a spot move cancels stale quotes before the venue book moves. `propagate` applies that to a
`Fair`. The live app and `backtest/sim.py` both call these functions.

Missing prints (audit M9): the IndexFeed skips a late whole second. `fair` fills a single
isolated missing print with the average of its neighbours and counts it in
`Fair.interpolated`. Two missing in a row, or a neighbour not yet published, still raise.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, replace

from scipy.stats import norm

from model.discrete import Grid, fair_value, moments


@dataclass(frozen=True)
class Fair:
    p_model: float
    p: float                  # blended fair value of Up
    delta_c_per_bp: float     # cents of p per bp of the index (model)
    z: float
    interpolated: int = 0     # grid prints filled from their neighbours (M9); 0 = none


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def expit(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-x))


def blend(p_model: float, mid: float | None, model_weight: float) -> float:
    if mid is None or not 0.0 < mid < 1.0:
        return p_model
    return expit(model_weight * logit(p_model) + (1 - model_weight) * logit(mid))


_Z_CLIP = 1e-12   # keeps Phi^-1 finite (|z| <= ~7) for a model that is all but decided


def _probit(p: float) -> float:
    return float(norm.ppf(min(max(p, _Z_CLIP), 1.0 - _Z_CLIP)))


def spot_propagated_mid(book_mid: float, p_model_now: float,
                        p_model_at_book: float | None) -> float:
    """Shift the venue mid by the model's move since the book frame, in z: the model is
    p = Phi(z), so the mid moves as Phi(Phi^-1(mid) + z_now - z_at_book), clamped to
    [0.01, 0.99]. This prices the spot move at the venue's own moneyness. (Until Dec 7 the
    shift was in logit, which on a probit model over-amplifies whenever the model sits
    further in the tail than the mid: mid 0.90, model 0.995, a 0.3 z move gave 0.796
    against 0.837; external review round 6, checked.) With no model value at the book, or no
    shift, `book_mid` is returned exactly, so a fresh venue frame keeps its own mid."""
    if p_model_at_book is None:
        return book_mid
    dz = _probit(p_model_now) - _probit(p_model_at_book)
    if abs(dz) < 1e-12:
        return book_mid
    shifted = float(norm.cdf(_probit(book_mid) + dz))
    return min(max(shifted, 0.01), 0.99)


def propagate(fv: Fair, book_mid: float | None, p_model_at_book: float | None) -> Fair:
    """`fv` with p moved from the book frame by the spot innovation (audit B5). `fv` is
    returned unchanged when the book has no mid or the model value at the book is unknown."""
    if book_mid is None or p_model_at_book is None:
        return fv
    return replace(fv, p=spot_propagated_mid(book_mid, fv.p_model, p_model_at_book))


def fair(now: float, window_start: float, window_end: float, k: float | None,
         prints: Callable[[float], float | None], i_hat: float, sigma: float,
         s_e_bp: float, mid: float | None, model_weight: float) -> Fair:
    """Raises ValueError if a print the grid needs is missing, beyond one isolated second
    (no quoting on a guess). A single gap whose neighbours are both published is replaced by
    their average and counted in `Fair.interpolated` (audit M9)."""
    filled = 0

    def print_or_interpolate(s: float) -> float | None:
        nonlocal filled
        v = prints(s)
        # Only a second whose successor is already published can be bracketed: never read
        # a print after `now`.
        if v is not None or s + 1.0 > now:
            return v
        before, after = prints(s - 1.0), prints(s + 1.0)
        if before is None or after is None:
            return None
        filled += 1
        return 0.5 * (before + after)

    m = moments(now=now, close=Grid(last=window_end - 1), open_=Grid(last=window_start - 1),
                k=k, prints=print_or_interpolate, i_hat=i_hat, sigma=sigma,
                s_e=s_e_bp * 1e-4 * i_hat)
    fv = fair_value(m, i_hat)
    return Fair(fv.p, blend(fv.p, mid, model_weight), fv.delta_c_per_bp, fv.z, filled)
