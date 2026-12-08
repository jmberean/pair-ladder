"""Exit manager (plan 7.5): hold, reduce passively, or exit as a taker; never entry price.

    hold value per contract = p_fair - k q,  k = gamma p(1 - p) (`gamma` > 0, plan 7.5) or h / q_max
    aggressive: exit x when  touch - fee - buffer >= p_fair - k (q - x/2)   (long Up)
    With gamma, holding risk is settlement variance p(1 - p), not quoting latency h: in a vol
    spike h widens and the h form fired taker exits though the position's risk had not changed
    (external review round 6).
                touch = best bid for a long; fee = the US taker fee per contract, net of the
                API rebate unless `fee_unrebated`
    forced:     beyond q_max, exit the excess at the touch whatever the price
A short (long Down) mirrors it at the best ask. Nothing here looks at entry price.

Guards on the aggressive exit (forced exits keep the limit, so they skip the minimum size):
  - `min_qty`: a position below this many contracts is not taker-exited (its fee is not
    worth the gain; passive quotes reduce it).
  - `buffer`: the gain over hold must clear the fee plus this buffer (price units).
  - `fee_unrebated`: take the fee at the full taker rate, not the rebated one.
  - `max_book_age_s`: no exit at all, forced ones included, when the venue book trails the
    fair value's input by more than this. The touch is then not the price the fair value
    was computed against (a spot-shifted p_fair against an unrefreshed book).
"""

from __future__ import annotations

from dataclasses import dataclass

from ledger.fees import us_taker_fee


@dataclass(frozen=True)
class Exit:
    side: str        # "ask" sells Up (reduces a long); "bid" buys Up (reduces a short)
    qty: float
    price: float
    reason: str


def net_fee_per_contract(theta: float, rebate: float, qty: float, price: float) -> float:
    gross = float(us_taker_fee(f"{theta}", f"{qty}", f"{price:.2f}"))
    return gross * (1 - rebate) / qty


def exit_decision(q: float, p_fair: float, h: float, q_max: float, bid: float | None,
                  ask: float | None, theta: float, rebate: float, *,
                  buffer: float = 0.0, min_qty: float = 0.0, fee_unrebated: bool = False,
                  book_age_s: float = 0.0, max_book_age_s: float | None = None,
                  gamma: float = 0.0) -> Exit | None:
    """Others' best bid and ask (our own quotes are cancelled before any exit).

    The keyword arguments default to the original rule (no buffer, no minimum, rebated fee,
    no staleness guard)."""
    if abs(q) < 1e-9:
        return None
    if max_book_age_s is not None and book_age_s > max_book_age_s:
        return None
    long = q > 0
    touch = bid if long else ask
    if touch is None:
        return None
    side = "ask" if long else "bid"
    excess = abs(q) - q_max
    if excess > 1e-9:
        return Exit(side, round(excess, 2), touch, "forced: beyond q_max")
    if abs(q) + 1e-9 < min_qty:
        return None
    rate = 0.0 if fee_unrebated else rebate
    skew = gamma * p_fair * (1.0 - p_fair) if gamma > 0 else h / q_max
    for x in sorted({round(abs(q), 2), 1.0}, reverse=True):
        if x > abs(q) + 1e-9 or x <= 0:
            continue
        fee = net_fee_per_contract(theta, rate, x, touch)
        if long and touch - fee - buffer >= p_fair - skew * (q - x / 2):
            return Exit(side, x, touch, "aggressive: bid beats risk-adjusted hold")
        if not long and touch + fee + buffer <= p_fair + skew * (abs(q) - x / 2):
            return Exit(side, x, touch, "aggressive: ask beats risk-adjusted hold")
    return None
