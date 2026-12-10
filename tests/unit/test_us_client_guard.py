"""UsClient guard and response rules (audit W6-6, W6-7, W6-13) on a fake transport: a preview is
held to the guard, and on a create or modify only a 2xx is a success."""

from __future__ import annotations

import base64
import logging

import httpx
import pytest

from risk.guard import Caps, Guard, GuardError
from venues.pm_us.auth import Signer
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient, UsSettings

SETTINGS = UsSettings("https://api.test", "https://gw.test", "wss://api.test", 1000.0, 4,
                      5.0, 0, "test")
SECRET = base64.b64encode(bytes(range(32))).decode()
SLUG = "cpc-btc-updown-5m-2026-12-01-0105z"


def make(handler, *, guard_check=lambda req: None, guard_release=None) -> UsClient:
    return UsClient(SETTINGS, Signer.from_secret("kid", SECRET), guard_check,
                    httpx.MockTransport(handler), guard_release=guard_release)


def order(px: str = "0.50", qty: float = 1) -> dict:
    return {"marketSlug": SLUG, "intent": "ORDER_INTENT_BUY_LONG", "quantity": qty,
            "price": {"value": px, "currency": "USD"}, "type": "ORDER_TYPE_LIMIT"}


def make_guard(tmp_path) -> Guard:
    caps = Caps(max_loss_usd=10.0, max_order_contracts=5.0, max_position_contracts=10.0,
                max_open_orders=4, allowed_slug_prefixes=("cpc-btc-updown-",),
                kill_file=tmp_path / "KILL")
    guard = Guard(caps, "yes")
    guard.sync(cash=10.0, open_orders=[], net_up={})
    return guard


# ---- preview is a keyed POST held to the guard (W6-6) -------------------------------------

async def test_preview_without_a_guard_refuses_and_sends_nothing():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={})

    async with make(handler, guard_check=None) as c:
        with pytest.raises(RuntimeError, match="guard"):
            await c.preview(order())
    assert calls == []


async def test_preview_the_guard_refuses_is_not_sent():
    calls = []

    def refuse(req):
        raise GuardError("loss budget")

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={})

    async with make(handler, guard_check=refuse) as c:
        with pytest.raises(GuardError):
            await c.preview(order())
    assert calls == []


async def test_a_checked_preview_is_sent_and_its_reservation_given_back():
    checked, released, calls = [], [], []

    def handler(req):
        calls.append(req)
        return httpx.Response(200, json={"cost": "0.50"})

    async with make(handler, guard_check=checked.append,
                    guard_release=released.append) as c:
        out = await c.preview(order())
    assert out == {"cost": "0.50"} and len(calls) == 1
    assert checked == released == [order()]


async def test_a_preview_leaves_the_guard_budget_as_it_found_it(tmp_path):
    guard = make_guard(tmp_path)

    def handler(req):
        return httpx.Response(200, json={})

    async with make(handler, guard_check=guard.check, guard_release=guard.release) as c:
        await c.preview(order(qty=5))
    assert guard.pending == [] and guard._pending_keys == []
    assert guard.loss_used() == pytest.approx(0.0)


# ---- on a create or modify only a 2xx is a success (W6-7) --------------------------------

async def test_create_answered_3xx_is_unknown_state_and_sent_once():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(302, headers={"location": "https://elsewhere.test/"},
                              json={"id": "o1"})

    async with make(handler) as c:
        with pytest.raises(OrderStateUnknown):
            await c.create(order())
    assert len(calls) == 1


async def test_create_with_an_empty_2xx_body_has_no_order_id_so_it_is_unknown():
    def handler(req):
        return httpx.Response(200)

    async with make(handler) as c:
        with pytest.raises(OrderStateUnknown, match="no order id"):
            await c.create(order())


async def test_create_with_a_2xx_body_returns_it():
    def handler(req):
        return httpx.Response(200, json={"id": "o1", "executions": [], "pending": False})

    async with make(handler) as c:
        out = await c.create(order())
    assert out["id"] == "o1"


async def test_create_answered_4xx_is_a_definite_refusal_not_unknown():
    def handler(req):
        return httpx.Response(400, text='{"code":"POST_ONLY_WOULD_CROSS"}')

    async with make(handler) as c:
        with pytest.raises(ApiError) as e:
            await c.create(order())
    assert e.value.status == 400


async def test_modify_answered_3xx_is_unknown_state():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(301, headers={"location": "https://elsewhere.test/"})

    async with make(handler) as c:
        with pytest.raises(OrderStateUnknown):
            await c.modify("o1", {"marketSlug": SLUG, "quantity": 1},
                           "ORDER_INTENT_BUY_LONG")
    assert len(calls) == 1


async def test_modify_answered_2xx_is_a_success_whatever_the_body():
    # the modify body is not read (the venue's modify answer is not used), so a 2xx stands
    def handler(req):
        return httpx.Response(200)

    async with make(handler) as c:
        await c.modify("o1", {"marketSlug": SLUG, "quantity": 1}, "ORDER_INTENT_BUY_LONG")


# ---- the websockets loggers are held at WARNING (W6-13) ----------------------------------

def test_websockets_loggers_are_held_at_warning_on_import():
    import venues.pm_us.client  # noqa: F401  (the import sets the level)

    assert logging.getLogger("websockets").level == logging.WARNING


async def test_create_answered_a_cloudflare_520_is_unknown_state_and_sent_once():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(520, text="origin error")

    async with make(handler) as c:
        with pytest.raises(OrderStateUnknown):
            await c.create(order())
    assert len(calls) == 1
