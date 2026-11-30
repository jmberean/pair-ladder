"""Taker fees. Rates come from market metadata at runtime, never constants here.

International: fee = rate x C x (p (1 - p))^exponent, unrounded (VERIFY rounding).
Polymarket US: fee = Theta x C x p (1 - p), rounded to the cent per order with
banker's rounding (plan_v2.md Appendix B).
"""

from __future__ import annotations

from decimal import ROUND_HALF_EVEN, Decimal


def intl_taker_fee(rate: float, contracts: float, price: float, exponent: float = 1.0) -> float:
    return rate * contracts * (price * (1 - price)) ** exponent


def us_taker_fee(theta: Decimal | str, contracts: Decimal | str | int,
                 price: Decimal | str) -> Decimal:
    """Per-order fee in dollars, rounded half-even to the cent."""
    th, c, p = Decimal(str(theta)), Decimal(str(contracts)), Decimal(str(price))
    return (th * c * p * (1 - p)).quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
