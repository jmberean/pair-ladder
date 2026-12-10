import base64
import json
import logging
import uuid

import httpx
import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from risk.guard import Caps, Guard, GuardError
from venues.pm_us.account import net_up, usd_cash
from venues.pm_us.auth import CredentialError, Signer
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient, UsSettings, _query
from venues.pm_us.markets import current_window, top_of_book, updown_windows
from venues.pm_us.orders import (
    ConventionUnverified,
    Quote,
    intent_for,
    order_request,
    venue_price,
    worst_case_cost,
)
from venues.pm_us.sanitize import Scrubber

SEED = bytes(range(32))
SECRET = base64.b64encode(SEED).decode()
SLUG = "cpc-btc-updown-5m-2026-12-01-0105z"


# ---- auth --------------------------------------------------------------------------------

def test_signature_is_ed25519_over_timestamp_method_path():
    s = Signer.from_secret("kid", SECRET)
    h = s.headers("post", "/v1/orders", ts_ms=1700000000000)
    assert h["X-PM-Access-Key"] == "kid" and h["X-PM-Timestamp"] == "1700000000000"
    pub = Ed25519PrivateKey.from_private_bytes(SEED).public_key()
    pub.verify(base64.b64decode(h["X-PM-Signature"]), b"1700000000000POST/v1/orders")


def test_64_byte_secret_uses_seed_and_bad_secrets_rejected():
    pub = Ed25519PrivateKey.from_private_bytes(SEED).public_key().public_bytes(
        Encoding.Raw, PublicFormat.Raw)
    s64 = Signer.from_secret("k", base64.b64encode(SEED + pub).decode())
    s32 = Signer.from_secret("k", SECRET)
    assert s64.headers("GET", "/a", 1) == s32.headers("GET", "/a", 1)
    with pytest.raises(CredentialError):
        Signer.from_secret("k", base64.b64encode(b"short").decode())
    with pytest.raises(CredentialError):
        Signer.from_secret("k", "not base64!!")
    with pytest.raises(ValueError):
        s32.headers("GET", "/v1/orders/open?slugs=x")
    assert SECRET not in repr(s32)


def test_query_matches_sdk():
    assert _query({"a": None, "b": True, "slugs": ["x", "y"], "n": 5}) == [
        ("b", "true"), ("slugs", "x"), ("slugs", "y"), ("n", "5")]


# ---- client ------------------------------------------------------------------------------

SETTINGS = UsSettings("https://api.test", "https://gw.test", "wss://api.test", 1000.0, 4,
                      5.0, 2, "test")


def make_client(handler, guard_check=lambda req: None, signer=True):
    return UsClient(SETTINGS, Signer.from_secret("kid", SECRET) if signer else None,
                    guard_check, httpx.MockTransport(handler))


async def test_keyed_calls_signed_public_calls_not():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        if req.url.path.endswith("/book"):
            return httpx.Response(200, json={"marketData": {"bids": [], "offers": []}})
        return httpx.Response(200, json={"balances": [{"currency": "USD",
                                                        "currentBalance": 25.0}]})

    async with make_client(handler) as c:
        await c.book(SLUG)
        assert usd_cash(await c.balances()) == 25.0
    assert "x-pm-signature" not in seen[0].headers and seen[0].url.host == "gw.test"
    assert seen[1].headers["x-pm-access-key"] == "kid" and seen[1].url.host == "api.test"


async def test_create_needs_guard_and_is_never_retried():
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(503, text="busy")

    async with make_client(handler, guard_check=None) as c:
        with pytest.raises(RuntimeError, match="guard"):
            await c.create({"marketSlug": SLUG})
    assert calls == []
    async with make_client(handler) as c:
        with pytest.raises(OrderStateUnknown):
            await c.create({"marketSlug": SLUG})
    assert len(calls) == 1


async def test_create_transport_error_is_unknown_state_and_4xx_is_api_error():
    def boom(req):
        raise httpx.ConnectTimeout("t", request=req)

    async with make_client(boom) as c:
        with pytest.raises(OrderStateUnknown):
            await c.create({"marketSlug": SLUG})

    def reject(req):
        return httpx.Response(400, text='{"code":"POST_ONLY_WOULD_CROSS"}')

    async with make_client(reject) as c:
        with pytest.raises(ApiError) as e:
            await c.create({"marketSlug": SLUG})
    assert e.value.status == 400 and "POST_ONLY" in e.value.body


async def test_get_and_cancel_are_retried():
    n = {"get": 0, "cancel": 0}

    def handler(req):
        key = "cancel" if "cancel" in req.url.path else "get"
        n[key] += 1
        if n[key] == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"orders": [], "canceledOrderIds": ["o1"]})

    async with make_client(handler) as c:
        assert await c.open_orders([SLUG]) == []
        assert await c.cancel_all([SLUG]) == ["o1"]
    assert n == {"get": 2, "cancel": 2}


async def test_modify_passes_intent_to_guard_but_not_venue():
    checked, bodies = [], []

    def handler(req):
        bodies.append(json.loads(req.content))
        return httpx.Response(200)

    async with make_client(handler, guard_check=checked.append) as c:
        await c.modify("o1", {"marketSlug": SLUG, "quantity": 1}, "ORDER_INTENT_BUY_LONG")
    assert checked[0]["intent"] == "ORDER_INTENT_BUY_LONG"
    assert "intent" not in bodies[0]


async def test_500_on_a_create_or_modify_is_unknown_state_and_sent_once():
    # audit B4: a 500 can follow a placed order, so it is not a definite refusal
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(500, text="internal")

    async with make_client(handler) as c:
        with pytest.raises(OrderStateUnknown):
            await c.create({"marketSlug": SLUG})
        with pytest.raises(OrderStateUnknown):
            await c.modify("o1", {"marketSlug": SLUG, "quantity": 1}, "ORDER_INTENT_BUY_LONG")
    assert len(calls) == 2


async def test_500_on_a_get_and_on_a_cancel_is_still_retried():
    n = {"get": 0, "cancel": 0}

    def handler(req):
        key = "cancel" if "cancel" in req.url.path else "get"
        n[key] += 1
        if n[key] == 1:
            return httpx.Response(500, text="internal")
        return httpx.Response(200, json={"orders": [], "canceledOrderIds": ["o1"]})

    async with make_client(handler) as c:
        assert await c.open_orders([SLUG]) == []
        assert await c.cancel_all([SLUG]) == ["o1"]
    assert n == {"get": 2, "cancel": 2}


async def test_each_create_and_modify_carries_a_fresh_idempotency_key():
    keys = []

    def handler(req):
        keys.append(req.headers.get("Idempotency-Key"))
        return httpx.Response(200, json={"id": "o1"})

    async with make_client(handler) as c:
        await c.create({"marketSlug": SLUG})
        await c.create({"marketSlug": SLUG})
        await c.modify("o1", {"marketSlug": SLUG, "quantity": 1}, "ORDER_INTENT_BUY_LONG")
    assert all(k and uuid.UUID(k).version == 4 for k in keys)
    assert len(set(keys)) == 3


async def test_retries_of_one_logical_call_reuse_its_idempotency_key():
    seen = []

    def handler(req):
        seen.append(req.headers.get("Idempotency-Key"))
        return httpx.Response(503) if len(seen) == 1 else httpx.Response(200, json={"id": "o1"})

    async with make_client(handler) as c:
        await c._call("POST", "/v1/orders", body={"marketSlug": SLUG}, idem_key="k-1")
    assert seen == ["k-1", "k-1"]


async def test_idempotency_key_never_reaches_the_raw_io_record_or_a_log(caplog):
    caplog.set_level(logging.DEBUG)
    keys, records = [], []

    def handler(req):
        keys.append(req.headers["Idempotency-Key"])
        if len(keys) == 1:
            return httpx.Response(200, json={"id": "o1"})
        if len(keys) == 2:
            return httpx.Response(400, text='{"code":"POST_ONLY_WOULD_CROSS"}')
        return httpx.Response(500, text="internal")

    c = UsClient(SETTINGS, Signer.from_secret("kid", SECRET), lambda req: None,
                 httpx.MockTransport(handler), io_log=records.append, scrubber=Scrubber())
    async with c:
        await c.create({"marketSlug": SLUG})
        with pytest.raises(ApiError):
            await c.create({"marketSlug": SLUG})
        with pytest.raises(OrderStateUnknown) as unknown:
            await c.modify("o1", {"marketSlug": SLUG, "quantity": 1}, "ORDER_INTENT_BUY_LONG")
    assert len(records) == 3 and all("headers" not in r for r in records)
    text = json.dumps(records) + caplog.text + str(unknown.value)
    assert not any(k in text for k in keys)


# ---- Up-terms orders ---------------------------------------------------------------------

@pytest.mark.parametrize("side,q,intent", [
    ("bid", 0, "ORDER_INTENT_BUY_LONG"), ("bid", 3, "ORDER_INTENT_BUY_LONG"),
    ("bid", -2, "ORDER_INTENT_SELL_SHORT"), ("ask", 0, "ORDER_INTENT_BUY_SHORT"),
    ("ask", -1, "ORDER_INTENT_BUY_SHORT"), ("ask", 2, "ORDER_INTENT_SELL_LONG")])
def test_intent_for(side, q, intent):
    assert intent_for(side, q) == intent


def test_short_price_convention():
    assert venue_price("ORDER_INTENT_BUY_LONG", 0.42, "unverified") == 0.42
    assert venue_price("ORDER_INTENT_BUY_SHORT", 0.42, "yes") == 0.42
    assert venue_price("ORDER_INTENT_BUY_SHORT", 0.42, "no") == 0.58
    with pytest.raises(ConventionUnverified):
        venue_price("ORDER_INTENT_SELL_SHORT", 0.42, "unverified")


def test_order_request_reduce_only_and_post_only():
    r = order_request(Quote(SLUG, "ask", 0.55, 5), net_up=2, convention="unverified")
    assert r["intent"] == "ORDER_INTENT_SELL_LONG" and r["quantity"] == 2
    assert r["participateDontInitiate"] is True and r["price"]["value"] == "0.55"
    with pytest.raises(ValueError):
        order_request(Quote(SLUG, "bid", 1.0, 1), 0, "yes")


def test_worst_case_cost():
    assert worst_case_cost("ORDER_INTENT_BUY_LONG", 0.40, 2, "yes") == pytest.approx(0.80)
    assert worst_case_cost("ORDER_INTENT_BUY_SHORT", 0.40, 2, "yes") == pytest.approx(1.20)
    assert worst_case_cost("ORDER_INTENT_BUY_SHORT", 0.60, 2, "no") == pytest.approx(1.20)
    assert worst_case_cost("ORDER_INTENT_BUY_SHORT", 0.97, 1, "unverified") == 0.97
    assert worst_case_cost("ORDER_INTENT_SELL_LONG", 0.40, 2, "yes") == 0.0


# ---- guard -------------------------------------------------------------------------------

def guard(tmp_path, **kw):
    caps = dict(max_loss_usd=10.0, max_order_contracts=5.0, max_position_contracts=10.0,
                max_open_orders=4, allowed_slug_prefixes=("cpc-btc-updown-",),
                kill_file=tmp_path / "KILL")
    caps.update(kw)
    return Guard(Caps(**caps), "yes")


def buy(px, qty=1, slug=SLUG, intent="ORDER_INTENT_BUY_LONG"):
    return {"marketSlug": slug, "intent": intent, "quantity": qty,
            "price": {"value": f"{px:.2f}", "currency": "USD"}}


def test_guard_requires_sync_and_counts_budget(tmp_path):
    g = guard(tmp_path)
    with pytest.raises(GuardError, match="synced"):
        g.check(buy(0.5))
    g.sync(100.0, [], {})
    g.sync(96.0, [{"intent": "ORDER_INTENT_BUY_LONG", "price": {"value": "0.50"},
                   "leavesQuantity": "4"}], {SLUG: 4})
    assert g.loss_used() == pytest.approx(4.0 + 2.0)  # cash drop + resting bid
    g.check(buy(0.80, 5))                              # 6 + 4 = 10, allowed
    with pytest.raises(GuardError, match="loss budget"):
        g.check(buy(0.02))                             # pending counts
    g.sync(105.0, [], {})                              # a win frees the budget
    assert g.loss_used() == 0.0


def test_guard_caps(tmp_path):
    g = guard(tmp_path)
    g.sync(100.0, [], {SLUG: 8})
    with pytest.raises(GuardError, match="not allowed"):
        g.check(buy(0.5, slug="cpc-eth-updown-5m-x"))
    with pytest.raises(GuardError, match="size"):
        g.check(buy(0.5, qty=6))
    with pytest.raises(GuardError, match="position"):
        g.check(buy(0.5, qty=3))
    g.check(buy(0.5, qty=3, intent="ORDER_INTENT_BUY_SHORT"))  # reduces exposure side
    for _ in range(2):
        g.check(buy(0.1))
    # Pending buys count as filled (Codex audit #5): +8 and two pending makes a third reach +11.
    with pytest.raises(GuardError, match="position could reach"):
        g.check(buy(0.1))
    g.check(buy(0.1, intent="ORDER_INTENT_BUY_SHORT"))
    with pytest.raises(GuardError, match="open order cap"):
        g.check(buy(0.1, intent="ORDER_INTENT_BUY_SHORT"))


def test_guard_position_cap_counts_resting_orders(tmp_path):
    g = guard(tmp_path)
    resting_bid = {"intent": "ORDER_INTENT_BUY_LONG", "price": {"value": "0.40"},
                   "leavesQuantity": "1", "marketSlug": SLUG}
    g.sync(100.0, [resting_bid], {SLUG: 9})
    with pytest.raises(GuardError, match="position could reach"):
        g.check(buy(0.4))                                       # +9, 1 resting, +1 more = 11
    g.check(buy(0.4, intent="ORDER_INTENT_SELL_LONG"))          # reducing is fine


def test_guard_kill_file_and_trip(tmp_path):
    g = guard(tmp_path)
    g.sync(100.0, [], {})
    (tmp_path / "KILL").touch()
    with pytest.raises(GuardError, match="kill file"):
        g.check(buy(0.5))
    (tmp_path / "KILL").unlink()
    with pytest.raises(GuardError, match="killed"):  # stays tripped
        g.check(buy(0.5))


# ---- markets and account -----------------------------------------------------------------

def mk(slug, start, end, sym="btc", hz="5m", status="MARKET_STATUS_OPEN"):
    return {"slug": slug, "status": status, "orderPriceMinTickSize": 0.01,
            "minimumTradeQty": 0.01, "feeCoefficient": 0.11,
            "assetPriceTerms": {"marketType": "ASSET_PRICE_MARKET_TYPE_UP_DOWN",
                                "asset": {"symbol": sym}, "horizon": hz,
                                "windowStart": start, "windowEnd": end}}


def test_updown_windows_and_current():
    ms = [mk("b", "2026-12-01T01:05:00Z", "2026-12-01T01:10:00Z"),
          mk("a", "2026-12-01T01:00:00Z", "2026-12-01T01:05:00Z"),
          mk("e", "2026-12-01T01:00:00Z", "2026-12-01T01:05:00Z", sym="eth"),
          mk("h", "2026-12-01T01:00:00Z", "2026-12-01T02:00:00Z", hz="1h"),
          {"slug": "other", "assetPriceTerms": {"marketType": "X"}}]
    ws = updown_windows(ms, "btc", "5m")
    assert [w.slug for w in ws] == ["a", "b"]
    now = ws[0].start + 299
    assert current_window(ws, now).slug == "a"
    assert current_window(ws, now + 1).slug == "b"


def test_top_of_book_and_account():
    book = {"bids": [{"px": {"value": "0.40"}, "qty": "5"}, {"px": {"value": "0.41"},
                                                               "qty": "0"}],
            "offers": [{"px": {"value": "0.43"}, "qty": "1"}]}
    assert top_of_book(book) == (0.40, 0.43)
    assert top_of_book({}) == (None, None)
    pos = {"a": {"netPositionDecimal": "-2"}, "b": {"netPositionDecimal": "0"},
           "c": {"netPositionDecimal": "3", "expired": True}}
    assert net_up(pos) == {"a": -2.0}


def test_usd_cash_nets_the_short_margin_requirement():
    """Live run 20261207T161708Z-8647: a BUY_SHORT at 0.21 credited +0.21 to currentBalance
    and booked a 1.00 marginRequirement; net cash fell 0.79, as our models assume."""
    from venues.pm_us.account import usd_cash
    before = [{"currency": "USD", "currentBalance": 34.6236, "marginRequirement": 0,
               "buyingPower": 34.6236}]
    after = [{"currency": "USD", "currentBalance": 34.8336, "marginRequirement": 1,
              "buyingPower": 33.8336}]
    assert usd_cash(after) - usd_cash(before) == pytest.approx(-0.79)
    assert usd_cash(after) == pytest.approx(after[0]["buyingPower"])
    assert usd_cash([{"currency": "USD", "currentBalance": 25.0}]) == 25.0   # field absent


async def test_a_kill_file_seen_after_the_waits_stops_the_create_before_the_wire():
    """Codex audit #2: the kill check runs again after the semaphore and limiter waits."""
    from venues.pm_us.client import SendAborted
    sent, released = [], []

    def handler(req):
        sent.append(req)
        return httpx.Response(200, json={"id": "o1"})

    c = UsClient(SETTINGS, Signer.from_secret("kid", SECRET), lambda req: None,
                 httpx.MockTransport(handler), guard_release=released.append,
                 kill_check=lambda: "kill file data/live_us/KILL present")
    async with c:
        with pytest.raises(SendAborted):
            await c.create({"marketSlug": "x", "intent": "ORDER_INTENT_BUY_LONG"})
    assert sent == [] and len(released) == 1


async def test_a_2xx_without_an_order_id_is_an_unknown_state():
    """Codex audit #8: placed or not, an order we can't track is an unknown state."""
    for body in ({}, {"id": None}, {"order": {"id": "o1"}}, ["x"]):
        def handler(req, body=body):
            return httpx.Response(200, json=body)
        async with make_client(handler) as c:
            with pytest.raises(OrderStateUnknown):
                await c.create({"marketSlug": "x", "intent": "ORDER_INTENT_BUY_LONG"})
