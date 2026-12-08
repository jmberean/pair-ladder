"""W6 audit: edge inputs to the pre-trade guard (risk/guard.py) and the request builder.

Guard.check() is exercised directly with hostile price and quantity values. order_request()
(venues/pm_us/orders.py), the only builder the app and the maker use, is run on the same values.
Nothing is sent: the guard and the builder are pure functions of their inputs.

Run: uv run python scripts/audit_r8/w6_c_guard_edges.py
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))

from risk.guard import Caps, Guard, GuardError  # noqa: E402
from venues.pm_us.orders import Quote, order_request  # noqa: E402

SLUG = "cpc-btc-updown-5m-audit"


def guard(cash: float = 10.0) -> Guard:
    caps = Caps(max_loss_usd=10.0, max_order_contracts=5.0, max_position_contracts=10.0,
                max_open_orders=4, allowed_slug_prefixes=("cpc-btc-updown-",),
                kill_file=Path("/nonexistent/audit/KILL"))
    g = Guard(caps, "yes")
    g.sync(cash=cash, open_orders=[], net_up={})
    return g


def req(price: str, qty, intent: str = "ORDER_INTENT_BUY_LONG") -> dict:
    return {"marketSlug": SLUG, "intent": intent, "price": {"value": price, "currency": "USD"},
            "quantity": qty}


def try_check(label: str, g: Guard, r: dict) -> None:
    try:
        g.check(r)
        print(f"  guard ACCEPTS {label:<34} loss_used now {g.loss_used()!r}")
    except GuardError as e:
        print(f"  guard refuses {label:<34} ({str(e)[:60]})")


def try_build(label: str, px: float, qty: float) -> None:
    try:
        r = order_request(Quote(SLUG, "bid", px, qty), 0.0, "yes")
        print(f"  order_request builds {label:<30} price {r['price']['value']}")
    except ValueError as e:
        print(f"  order_request refuses {label:<30} ({e})")


def main() -> None:
    print("1. Guard.check on hostile prices (1 contract unless noted; budget $10, cash $10)")
    for label, px in (("price 'nan'", "nan"), ("price 'inf'", "inf"),
                      ("price '-50' (negative cost)", "-50"), ("price '0.5'", "0.5"),
                      ("price '1e9'", "1e9")):
        try_check(label, guard(), req(px, 1.0))

    print("\n2. Does a NaN charge poison the budget for later orders (same sync window)?")
    g = guard()
    try_check("NaN price, first order", g, req("nan", 1.0))
    try_check("then 5 contracts at 0.99 ($4.95)", g, req("0.99", 5.0))
    print("  -> a NaN charge makes every later budget test compare against NaN, so the next "
          "orders pass")

    print("\n3. Negative price credits the budget (negative charge); reachable only if a caller")
    print("   skips order_request, which refuses it (section 5)")
    g = guard()
    try_check("price '-50' qty 1", g, req("-50", 1.0))
    print(f"  pending charges now {[round(x, 2) for x in g.pending]}; more orders after it:")
    for i in range(3):
        try_check(f"price '0.99' qty 5 #{i + 1} (cost $4.95)", g, req("0.99", 5.0))

    print("\n4. Quantity edge values")
    for label, qty in (("qty NaN", float("nan")), ("qty 0", 0.0), ("qty -1", -1.0),
                       ("qty 5.0001", 5.0001), ("qty inf", float("inf"))):
        try_check(label, guard(), req("0.50", qty))

    print("\n5. The builder that the app uses (venues/pm_us/orders.py order_request)")
    for label, px, qty in (("price nan", float("nan"), 1.0), ("price 0.995", 0.995, 1.0),
                           ("price 0.0", 0.0, 1.0), ("price 0.99", 0.99, 1.0),
                           ("qty 0", 0.5, 0.0)):
        try_build(label, px, qty)

    print("\n6. Post-only is a builder default, not a guard rule")
    r = order_request(Quote(SLUG, "bid", 0.5, 1.0), 0.0, "yes", post_only=False)
    g = guard()
    try_check("non-post-only BUY (maker flag off)", g, r)
    print("  the guard never reads participateDontInitiate: a taker order passes it "
          "if one is built")


if __name__ == "__main__":
    main()
