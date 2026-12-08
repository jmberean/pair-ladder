"""Guard input checks (audit W6-5): a NaN, an infinite, a negative or an out-of-band price, or a
quantity of zero or less, is refused with GuardError and never reaches the loss budget."""

from __future__ import annotations

import math

import pytest

from risk.guard import Caps, Guard, GuardError

SLUG = "cpc-btc-updown-5m-2026-12-01-0105z"
BUY_LONG = "ORDER_INTENT_BUY_LONG"


def make_guard(tmp_path) -> Guard:
    caps = Caps(max_loss_usd=10.0, max_order_contracts=5.0, max_position_contracts=10.0,
                max_open_orders=4, allowed_slug_prefixes=("cpc-btc-updown-",),
                kill_file=tmp_path / "KILL")
    guard = Guard(caps, "yes")
    guard.sync(cash=10.0, open_orders=[], net_up={})
    return guard


def order(price: str, qty="1") -> dict:
    return {"marketSlug": SLUG, "intent": BUY_LONG, "quantity": qty,
            "price": {"value": price, "currency": "USD"}}


@pytest.mark.parametrize("price", ["nan", "inf", "-inf", "-0.50", "0", "0.00", "0.001",
                                   "0.995", "1.00", "5"])
def test_a_price_outside_the_band_or_not_finite_is_refused(tmp_path, price):
    guard = make_guard(tmp_path)
    with pytest.raises(GuardError, match="price"):
        guard.check(order(price))
    assert guard.pending == [] and math.isfinite(guard.loss_used())


@pytest.mark.parametrize("price", ["0.01", "0.50", "0.99"])
def test_prices_at_the_band_edges_and_inside_are_accepted(tmp_path, price):
    guard = make_guard(tmp_path)
    guard.check(order(price))
    assert len(guard.pending) == 1 and math.isfinite(guard.loss_used())


@pytest.mark.parametrize("qty", ["0", "-1", "nan", "inf", "-inf"])
def test_a_quantity_that_is_not_a_positive_number_is_refused(tmp_path, qty):
    guard = make_guard(tmp_path)
    with pytest.raises(GuardError):
        guard.check(order("0.50", qty=qty))
    assert guard.pending == [] and math.isfinite(guard.loss_used())


@pytest.mark.parametrize("bad", [
    {"marketSlug": SLUG, "intent": BUY_LONG, "quantity": "1", "price": {"value": "abc"}},
    {"marketSlug": SLUG, "intent": BUY_LONG, "quantity": "1"},
    {"marketSlug": SLUG, "intent": BUY_LONG, "price": {"value": "0.50"}},
])
def test_a_malformed_order_is_a_guard_error_not_a_key_or_value_error(tmp_path, bad):
    guard = make_guard(tmp_path)
    with pytest.raises(GuardError, match="malformed"):
        guard.check(bad)
    assert guard.pending == []


def test_a_refused_nan_order_does_not_poison_later_orders(tmp_path):
    guard = make_guard(tmp_path)
    with pytest.raises(GuardError):
        guard.check(order("nan"))
    guard.check(order("0.50", qty="2"))      # a valid order after the refusal still passes
    assert math.isfinite(guard.loss_used())
    assert guard.loss_used() == pytest.approx(2 * 0.50)
