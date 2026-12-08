"""Quoter (plan 7.4): reservation price, half-spread, one level per side, no-quote rules.

    r   = p_fair - gamma q p(1 - p)   (`inv_gamma`; 0 keeps the older h q / q_max). Late in
          the window gamma ramps up to inv_gamma x late_gamma_mult (`late_ramp`, `gamma_eff`)
    h   = max(h_min, c0 + c1 x delta x sigma x sqrt(tau_gap) + c2 x toxicity)
    bid = min(floor(r - h), others' best bid + tick, others' best ask - tick)
    ask = max(ceil(r + h),  others' best ask - tick, others' best bid + tick)

"Others' best" leaves out our own resting size, so we never improve on ourselves, and
the clamps keep every quote post-only safe (never at or through the opposite touch).
A resting quote is kept (queue position) unless fair moved more than theta x h since it
was placed or it sits on the wrong side of r (within h/2). With `chase_touch` it is also
cancelled when it fell behind the touch (someone improved on it).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from strategy.live.params import LiveParams
from venues.pm_us.books import Book


@dataclass(frozen=True)
class Want:
    side: str      # "bid" | "ask", on Up
    price: float
    qty: float


def floor_tick(x: float, tick: float) -> float:
    return round(math.floor(x / tick + 1e-9) * tick, 2)


def ceil_tick(x: float, tick: float) -> float:
    return round(math.ceil(x / tick - 1e-9) * tick, 2)


def half_spread(p: LiveParams, delta_c_per_bp: float, sigma_bp: float,
                widen: float = 0.0, tox: float = 0.0) -> float:
    """h in price units. sigma_bp is per root-second; widen adds delta x s_e (7.3)."""
    lat = p.c1 * abs(delta_c_per_bp) / 100 * sigma_bp * math.sqrt(p.tau_gap_s)
    return max(p.h_min, p.c0 + lat + p.c2 * tox + widen)


def reservation(p_fair: float, q: float, h: float, q_max: float, gamma: float = 0.0) -> float:
    """r = p - gamma q p(1 - p) (plan 7.4); with gamma 0, the older h q / q_max."""
    if gamma > 0:
        return p_fair - gamma * q * p_fair * (1.0 - p_fair)
    return p_fair - h * q / q_max


def no_quote_reason(p: LiveParams, *, now: float, start: float, end: float, p_fair: float,
                    mid: float | None, delta_c_per_bp: float, sigma_bp: float, h: float,
                    nowcast_ok: bool, resting: bool = False) -> str | None:
    """Why not to quote now, or None. `resting`: we have quotes resting in this market, so
    the moneyness band is widened by `band_hysteresis` on both edges (enter inside the band,
    leave only beyond it plus the margin)."""
    left = end - now
    if now - start < p.min_seconds_after_open:
        return "too early in window"
    if left < p.stop_quoting_s:
        return "last seconds"
    near_50 = p.late_zone_lo < p_fair < p.late_zone_hi
    if left < p.late_zone_s and near_50:
        return "late zone"
    if not nowcast_ok and left < p.late_window_s and near_50:
        return f"nowcast off near 50c, last {p.late_window_s:g} s"
    # The band is checked before the one-sided book (2026-12-08, W2-2): time outside it is labelled
    # so, not hidden under "one-sided book" (the audit found 16.5% of the one-sided label's time
    # outside the band). A one-sided book has no mid, so the band is judged on the fair value
    # there. Either label means no quote: only the label changes, never the decision.
    ref = p_fair if mid is None else mid
    # Rounded: abs(0.70 - 0.5) is 0.19999999999999996 in floats, which put a 0.70 mid outside
    # a 0.20 band edge while 0.30 was inside (Dec 7 live decision rows).
    m = round(abs(ref - 0.5), 9)
    margin = p.band_hysteresis if resting else 0.0
    if not p.min_abs_moneyness - margin <= m <= p.max_abs_moneyness + margin:
        return "outside moneyness band"
    if mid is None:
        return "one-sided book"
    if (abs(delta_c_per_bp) / 100 * sigma_bp * math.sqrt(p.our_reaction_p95_s)
            >= p.delta_latency_frac * h):
        return "delta/latency rule"
    return None


def late_ramp(p: LiveParams, left_s: float | None) -> float:
    """0 before the ramp (or when off or left_s is None), rising linearly to 1 at stop_quoting_s."""
    if left_s is None or p.late_inv_start_s <= 0:
        return 0.0
    span = p.late_inv_start_s - p.stop_quoting_s
    return min(1.0, max(0.0, (p.late_inv_start_s - left_s) / span))


def gamma_eff(p: LiveParams, left_s: float | None) -> float:
    return p.inv_gamma * (1.0 + late_ramp(p, left_s) * (p.late_gamma_mult - 1.0))


def v_max_eff(p: LiveParams, left_s: float | None) -> float:
    """Terminal-sd budget: v_max_usd before the ramp; inside it, from late_v_start_usd (0 = start
    at v_max_usd) falling linearly to late_v_floor_usd at stop_quoting_s. Never above v_max_usd.
    Starting at v_max_usd made the ramp useless: v_max 5 is inert, so a linear fall from it still
    allowed ~6 contracts at 120 s left (r10 replay, Dec 8)."""
    if left_s is None or p.late_inv_start_s <= 0 or left_s > p.late_inv_start_s:
        return p.v_max_usd
    f = late_ramp(p, left_s)
    v0 = min(p.late_v_start_usd, p.v_max_usd) if p.late_v_start_usd > 0 else p.v_max_usd
    v1 = min(p.late_v_floor_usd, v0)
    return v0 + f * (v1 - v0)


def target_quotes(p: LiveParams, p_fair: float, h: float, q: float, book: Book,
                  own: dict[str, dict[float, float]], tick: float, *,
                  left_s: float | None = None) -> tuple[list[Want], float]:
    """Quotes to have resting and the reservation price r."""
    r = reservation(p_fair, q, h, p.q_max, gamma_eff(p, left_s))
    bb = book.best_excluding("bid", own.get("bid", {}))
    ba = book.best_excluding("ask", own.get("ask", {}))
    if bb is None or ba is None:
        return [], r
    bid = min(floor_tick(r - h, tick), round(bb + tick, 2), round(ba - tick, 2))
    ask = max(ceil_tick(r + h, tick), round(ba - tick, 2), round(bb + tick, 2))
    out = []
    if q + p.size <= p.q_max + 1e-9 and bid >= 0.01:
        out.append(Want("bid", bid, p.size))
    if q - p.size >= -p.q_max - 1e-9 and ask <= 0.99:
        out.append(Want("ask", ask, p.size))
    return out, r


def keep_resting(side: str, price: float, want: float | None, *, p_fair: float,
                 p_at_quote: float, r: float, h: float, theta: float,
                 others_best: float | None, throttled: bool = False,
                 chase_touch: bool = True) -> bool:
    """Keep a resting quote instead of cancel-replacing it (queue position matters).

    `throttled` (rate headroom low, kill switch 8) skips the requotes that are only price
    drift: a quote still on the safe side of r and behind no one stays, whatever its price.
    It does not keep a quote that is no longer wanted at all.

    `chase_touch` False keeps a safe quote that someone improved on, resting behind the
    touch (plan 7.4 allows "at or behind"). Dec 7 live run 2: another maker improved on 81
    of our 82 quotes within milliseconds, so chasing the touch cancel-replaced every quote
    after ~0.3 s and ran the account into 429s."""
    if want is None:
        return False
    if not throttled:
        if abs(price - want) < 1e-9:
            return True
        if abs(p_fair - p_at_quote) > theta * h:
            return False
    if side == "bid":
        safe = price <= r - h / 2 + 1e-9
        at_touch = others_best is not None and price >= others_best
    else:
        safe = price >= r + h / 2 - 1e-9
        at_touch = others_best is not None and price <= others_best
    return safe and (at_touch or not chase_touch)
