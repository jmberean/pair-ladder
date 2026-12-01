"""Account state from Polymarket US responses, in Up terms."""

from __future__ import annotations


def usd_cash(balances: list[dict]) -> float:
    """currentBalance of the USD balance. VERIFY whether resting bids reduce it; the guard
    is conservative either way (it adds resting-order cost on top)."""
    for b in balances:
        if b.get("currency", "USD") == "USD":
            return float(b["currentBalance"])
    raise ValueError("no USD balance in response")


def net_up(positions: dict[str, dict]) -> dict[str, float]:
    """Signed net position per market: + long Up (YES), - long Down (NO).

    VERIFY on the first short: netPositionDecimal is assumed negative for a short.
    """
    out = {}
    for slug, p in positions.items():
        if p.get("expired"):
            continue
        v = p.get("netPositionDecimal", p.get("netPosition"))
        if v not in (None, ""):
            q = float(v)
            if q:
                out[slug] = q
    return out
