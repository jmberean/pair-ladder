"""Account state from Polymarket US responses, in Up terms."""

from __future__ import annotations


def usd_cash(balances: list[dict]) -> float:
    """Cash in the sense our models use: `currentBalance - marginRequirement` of the USD
    balance.

    Seen on the wire Dec 7, 2026 (live run 20261207T161708Z-8647): opening a short (BUY_SHORT
    at Up price 0.21) credits the sale price to `currentBalance` (+0.21) and books a $1.00
    `marginRequirement` (the short's maximum payout); `buyingPower` is the difference. Net, the
    short cost 0.79, which is what our cash model, ledger and guard assume (buying Down at
    1 - p). Using `currentBalance` alone made kill switch 11 see an unexplained +1.00.
    Resting bids do not reduce `currentBalance` (settled Dec 7)."""
    for b in balances:
        if b.get("currency", "USD") == "USD":
            margin = b.get("marginRequirement") or 0
            return float(b["currentBalance"]) - float(margin)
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
