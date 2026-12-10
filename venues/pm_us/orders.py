"""Quotes in Up terms, mapped to Polymarket US v1 order requests.

A Polymarket US account holds one side per market. In Up terms (q > 0 long Up, q < 0
long Down):

    bid on Up:  q >= 0 -> BUY_LONG  (open or add long)
                q <  0 -> SELL_SHORT (buy back the short; size at most |q|)
    ask on Up:  q >  0 -> SELL_LONG (reduce long; size at most q)
                q <= 0 -> BUY_SHORT (open or add short)

The price sent for the two SHORT intents is a venue convention the docs contradict
(v2 page: always the YES price; v1 example: the NO price). It is a config value,
`[us] short_price_convention`, set to "yes" or "no" once a check on the wire has
settled it (`pl us-probe`, or the live app's own check at its first open window; see
venues/pm_us/venue_checks.py). While "unverified", short intents are refused.

`good_till` makes an order good-till-date (`goodTillTime`, RFC 3339 UTC): a dead-man
quote that the venue expires by itself if we stop refreshing it (plan 7.7).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from venues.pm_us.venue_checks import GTD, good_till_iso

LONG_INTENTS = {"ORDER_INTENT_BUY_LONG", "ORDER_INTENT_SELL_LONG"}
SHORT_INTENTS = {"ORDER_INTENT_BUY_SHORT", "ORDER_INTENT_SELL_SHORT"}


class ConventionUnverified(RuntimeError):
    pass


@dataclass(frozen=True)
class Quote:
    slug: str
    side: str          # "bid" | "ask", on Up
    price_up: float
    qty: float


def intent_for(side: str, net_up: float) -> str:
    if side == "bid":
        return "ORDER_INTENT_SELL_SHORT" if net_up < 0 else "ORDER_INTENT_BUY_LONG"
    if side == "ask":
        return "ORDER_INTENT_SELL_LONG" if net_up > 0 else "ORDER_INTENT_BUY_SHORT"
    raise ValueError(side)


def venue_price(intent: str, price_up: float, convention: str) -> float:
    if intent in LONG_INTENTS:
        return price_up
    if convention == "yes":
        return price_up
    if convention == "no":
        return round(1.0 - price_up, 2)
    raise ConventionUnverified("short-side price convention not verified; run pl us-probe")


def up_price(intent: str, venue_px: float, convention: str) -> float:
    """Inverse of venue_price."""
    return venue_price(intent, venue_px, convention)  # the map is its own inverse


def price_text(px: float, tick: float = 0.01) -> str:
    """The wire price with the precision of the market's tick: two decimals for a cent tick,
    three for 0.001 (audit #33: a sub-cent price was rounded to the cent on the wire)."""
    decimals = max(2, round(-math.log10(tick)))
    return f"{px:.{decimals}f}"


def order_request(q: Quote, net_up: float, convention: str, *, post_only: bool = True,
                  tif: str = "TIME_IN_FORCE_GOOD_TILL_CANCEL",
                  good_till: float | None = None, tick: float = 0.01) -> dict:
    if not 0.01 <= q.price_up <= 0.99:
        raise ValueError(f"price {q.price_up} outside 0.01..0.99")
    intent = intent_for(q.side, net_up)
    qty = q.qty
    if intent in ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_SELL_SHORT"):
        qty = min(qty, abs(net_up))  # reduce only; never flip through zero in one order
    if qty <= 0:
        raise ValueError("nothing to reduce")
    px = venue_price(intent, q.price_up, convention)
    req = {
        "marketSlug": q.slug,
        "intent": intent,
        "type": "ORDER_TYPE_LIMIT",
        "price": {"value": price_text(px, tick), "currency": "USD"},
        "quantity": qty,
        "tif": GTD if good_till is not None else tif,
        "participateDontInitiate": post_only,
        "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
    }
    if good_till is not None:
        req["goodTillTime"] = good_till_iso(good_till)
    return req


def worst_case_cost(intent: str, venue_px: float, qty: float, convention: str) -> float:
    """Most this order can lose if it fills: opening long at p loses p if Down wins;
    opening short at Up price p loses 1 - p if Up wins. Reducing orders free cash."""
    if intent in ("ORDER_INTENT_SELL_LONG", "ORDER_INTENT_SELL_SHORT"):
        return 0.0
    if intent in SHORT_INTENTS and convention not in ("yes", "no"):
        return qty * max(venue_px, 1.0 - venue_px)  # unverified: charge the worse reading
    p = up_price(intent, venue_px, convention)
    return qty * (p if intent == "ORDER_INTENT_BUY_LONG" else 1.0 - p)


def reduce_excess_cost(intent: str, venue_px: float, qty: float, held: float,
                       convention: str) -> float:
    """Most a reducing order can add to the loss: the part of its size past `held` (the
    position it can close) opens the other side. A SELL_LONG past the long opens a short at
    Up price p, worth 1 - p per contract; a SELL_SHORT past the short opens a long, worth p.
    Other intents: 0. With an unverified convention the SELL_SHORT price is read the worse
    way, as worst_case_cost does. A stale position estimate (M1) is what makes `held` wrong."""
    over = max(0.0, qty - held)
    if intent == "ORDER_INTENT_SELL_LONG":
        return over * (1.0 - venue_px)  # LONG intents are priced on Up already
    if intent == "ORDER_INTENT_SELL_SHORT":
        if convention not in ("yes", "no"):
            return over * max(venue_px, 1.0 - venue_px)
        return over * up_price(intent, venue_px, convention)
    return 0.0
