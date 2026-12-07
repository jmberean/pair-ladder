"""Drills for the order path: creates that are refused, fail or end in an unknown state, the
error and post-only breakers, the $10 guard, and the latency and rate-limit switches."""

import asyncio
import base64

import httpx
import pytest

from tests.fault.conftest import CROSS_BODY
from venues.pm_us.auth import Signer
from venues.pm_us.client import ApiError, OrderStateUnknown, UsClient, UsSettings


def cross(req):
    raise ApiError(400, CROSS_BODY, "/v1/orders")


def boom(req):
    raise ApiError(500, '{"message":"internal"}', "/v1/orders")


def acks(rig, ms, times):
    for t in times:
        rig.app.ack_ms.append(ms)
        rig.app.ack_t.append(t)


def test_k6_postonly_crossing_rejects_pause_only_their_own_breaker(rig):
    """Kill switch #6 (order reject rate), post-only crossings: ten crossing rejects in a row
    pause quoting on the post-only breaker. The genuine-error breaker never sees them, and
    nothing is sent while it is paused."""
    rig.frame()
    rig.venue.fail_create = cross
    for _ in range(10):
        rig.advance(5.1)                  # one reconcile per refusal: see the guard xfail below
        rig.frame()
        rig.tick()
    assert rig.app.stats["postonly_rejected"] == 10 and rig.app.stats["rejected"] == 0
    assert rig.app.stats["guard_blocked"] == 0
    detail = rig.breaker()["detail"]
    assert rig.breaker()["tripped"] and detail.startswith("post-only rejects"), detail
    assert "reject rate" not in detail
    rig.assert_held(ticks=3)


def test_k6_a_5xx_burst_on_create_trips_the_reject_breaker_and_stops_sending(rig):
    """Kill switch #6 (order reject rate), genuine errors: a burst of 500s on create trips
    the error breaker at ten orders, and no create goes out while it is paused."""
    rig.frame()
    rig.venue.fail_create = boom
    for _ in range(10):
        rig.advance(5.1)                  # one reconcile per refusal: see the guard xfail below
        rig.frame()
        rig.tick()
    assert rig.app.stats["rejected"] == 10 and rig.app.stats["postonly_rejected"] == 0
    assert rig.app.stats["guard_blocked"] == 0
    assert rig.breaker()["tripped"] and rig.breaker()["detail"].startswith("reject rate")
    rig.advance(0.2)                      # the next loop shows the pause as its reason
    rig.frame()
    rig.tick()
    assert rig.app.decision.reason.startswith("breaker: reject rate"), rig.app.decision.reason
    rig.assert_held(ticks=3)


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "BUG: a create the venue refused keeps its worst-case cost in Guard.pending until the next "
    "reconcile (up to 5 s). Four refusals within a second hit the open-order cap, so the "
    "fifth is refused as 'open order cap reached' with no order open. The reject breaker then "
    "counts guard refusals, not venue rejects, until the reconcile clears pending."))
def test_a_refused_create_does_not_hold_the_open_order_cap(rig):
    """Plan 7.6 pre-trade check: an order the venue refused is not resting, so it must not
    count against the open-order cap while waiting for the next reconcile."""
    rig.frame()
    rig.venue.fail_create = cross
    for _ in range(6):
        rig.advance(0.1)
        rig.frame()
        rig.tick()
    assert rig.app.stats["guard_blocked"] == 0, rig.app.stats


def test_order_state_unknown_on_create_is_sent_once_and_ends_the_run(rig):
    """Plan 7.7 unknown order state: a create that times out is never retried. The run ends,
    and the shutdown cancels every order on the window, including the one the venue placed
    without answering."""
    rig.frame()
    rig.venue.reply_lost = True
    with pytest.raises(OrderStateUnknown):
        asyncio.run(rig.app.run(duration_s=None))
    assert len(rig.venue.attempts) == 1, "the create was retried"
    assert rig.venue.orders == []
    kinds = [e["kind"] for e in rig.app.recent]
    assert "unknown_state" in kinds and "stop" in kinds


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "BUG: after OrderStateUnknown on create, LiveApp.tick does not reconcile before acting "
    "again. The client contract says the caller must reconcile first, but tick sends the "
    "quote again while the 5 s reconcile cadence has not come round. run() stops on the "
    "error, so the live loop is safe; tick() on its own is not."))
def test_order_state_unknown_is_reconciled_before_the_next_order(rig):
    """Plan 7.7: after an unknown create the next loop reconciles open orders before it
    sends anything else."""
    rig.frame()
    rig.venue.reply_lost = True
    with pytest.raises(OrderStateUnknown):
        rig.tick()
    rig.advance(0.05)
    rig.frame()
    rig.tick()
    calls = rig.venue.calls
    first = calls.index("create")
    rest = calls[first + 1:]
    assert "create" not in rest or "open_orders" in rest[:rest.index("create")], \
        f"sent again before reconciling: {rest}"


def test_k9_an_unknown_create_the_venue_placed_is_an_orphan_and_is_swept(rig):
    """Kill switch #9 (reconciliation), unknown create: the venue placed the order but the
    reply was lost, so this run does not track it. The next reconcile freezes quoting, the
    sweep cancels it, and nothing is sent until a manual reset."""
    rig.frame()
    rig.venue.reply_lost = True
    with pytest.raises(OrderStateUnknown):
        rig.tick()
    assert len(rig.venue.orders) == 1, "the venue should hold the order it placed"
    rig.advance(5.1)                       # the reconcile cadence comes round
    rig.frame()
    rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"
    assert rig.venue.orders == []
    rig.assert_held(ticks=3)
    rig.app.reset_recon_freeze(approved_by="drill", note="venue checked")
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


@pytest.mark.parametrize("reply, expected", [
    ("400", ApiError), ("429", ApiError), ("500", ApiError),
    ("502", OrderStateUnknown), ("503", OrderStateUnknown), ("504", OrderStateUnknown),
    ("timeout", OrderStateUnknown),
])
async def test_the_client_sends_a_create_once_and_classifies_each_failure(reply, expected):
    """Plan 7.7 and kill switch #6 inputs: a create goes out once. A 4xx, 429 or 500 is an
    ApiError (an order error the breaker counts); a 502, 503, 504 or a timeout is an
    OrderStateUnknown, which the app must not retry."""
    seed = bytes(range(32))
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        if reply == "timeout":
            raise httpx.ReadTimeout("read timed out", request=req)
        return httpx.Response(int(reply), text='{"message":"x"}')

    settings = UsSettings("https://api.test", "https://gw.test", "wss://api.test", 1000.0, 4,
                          5.0, 3, "test")
    client = UsClient(settings, Signer.from_secret("kid", base64.b64encode(seed).decode()),
                      lambda req: None, httpx.MockTransport(handler))
    async with client as c:
        with pytest.raises(expected) as e:
            await c.create({"marketSlug": "cpc-btc-updown-5m-2026-11-29-1010z"})
    assert len(calls) == 1, "a create was retried"
    if expected is ApiError:
        assert e.value.status == int(reply)


def test_guard_refuses_an_order_past_the_loss_cap_and_no_breaker_counts_it(rigs):
    """Plan 7.6 worst-case loss and the $10 guard: an order whose worst case would take the
    session past the cap never reaches the venue. The refusal is a guard event, not an order
    error, so no breaker trips. At the $10 cap the same quote goes up."""
    rig = rigs(loss_cap=0.5)               # the bid's worst case is 0.74: over the cap
    rig.frame()
    rig.tick(3)
    assert rig.venue.created == [] and rig.venue.orders == []
    assert rig.app.stats["guard_blocked"] >= 1
    assert rig.app.stats["rejected"] == 0 and rig.app.risk.paused(rig.now) is None
    assert rig.app.decision.reason is None   # the quote wanted is refused, not "no quote"
    ok = rigs(loss_cap=10.0)
    ok.quote()
    assert ok.app.stats["guard_blocked"] == 0


def test_k7_ack_latency_3x_widens_and_5x_cancels_then_clears(rig):
    """Kill switch #7 (ack latency): above 3x the baseline median the half-spread widens and
    the quotes stay up. Above 5x every quote is cancelled and nothing is sent until the acks
    are back near the baseline; then quoting resumes by itself."""
    rig.quote()
    h0 = rig.app.decision.h
    now = rig.now
    rig.app.ack_ms.clear()
    rig.app.ack_t.clear()
    acks(rig, 20.0, [now - 120 - i for i in range(20)])
    acks(rig, 70.0, [now - 5 - i for i in range(5)])       # 3.5x in the last minute
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.switch("k7_ack_widen")["tripped"]
    assert not rig.switch("k7_ack_cancel")["tripped"]
    assert rig.app.snapshot()["widen"] == rig.app.p.ack_widen_factor
    assert rig.venue.orders, "widening must not cancel"
    assert rig.app.decision.h == pytest.approx(1.5 * h0, rel=0.05)

    rig.app.ack_ms.clear()
    rig.app.ack_t.clear()
    acks(rig, 20.0, [now - 120 - i for i in range(20)])
    acks(rig, 120.0, [now - 5 - i for i in range(5)])      # 6x
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.switch("k7_ack_cancel")["tripped"] and rig.venue.orders == []
    rig.assert_held(ticks=3)

    rig.app.ack_ms.clear()
    rig.app.ack_t.clear()
    acks(rig, 20.0, [now - 120 - i for i in range(20)])
    acks(rig, 22.0, [now - 5 - i for i in range(5)])       # back to the baseline
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k7_ack_cancel")["tripped"]
    assert not rig.switch("k7_ack_widen")["tripped"]
    assert rig.venue.orders, rig.app.decision.reason


def test_k8_headroom_under_20_percent_for_30s_throttles_and_does_not_cancel(rig):
    """Kill switch #8 (rate headroom), throttle level: headroom below 20% for 30 s turns on
    the throttle. Quotes stay up, nothing is halted, and it clears only above 25%."""
    rig.quote()
    rig.venue.rate_headroom = lambda: 0.15
    for _ in range(29):
        rig.advance(1.0)
        rig.frame()
        rig.tick()
    assert not rig.switch("k8_throttle")["tripped"], "tripped before its 30 s dwell"
    for _ in range(2):
        rig.advance(1.0)
        rig.frame()
        rig.tick()
    assert rig.switch("k8_throttle")["tripped"] and rig.app.snapshot()["throttle"] is True
    assert not rig.switch("k8_cancel")["tripped"]
    assert rig.app.decision.halt is None and rig.venue.orders
    rig.venue.rate_headroom = lambda: 0.22     # under the clear level of 25%
    rig.advance(1.0)
    rig.frame()
    rig.tick()
    assert rig.switch("k8_throttle")["tripped"]
    rig.venue.rate_headroom = lambda: 0.26
    rig.advance(1.0)
    rig.frame()
    rig.tick()
    assert not rig.switch("k8_throttle")["tripped"]


def test_k8_headroom_under_5_percent_for_5s_cancels_everything_then_clears_with_hysteresis(rig):
    """Kill switch #8 (rate headroom), cancel level: headroom below 5% for 5 s cancels every
    quote and nothing is sent. It clears only above 10%, not at the first reading over 5%."""
    rig.quote()
    rig.venue.rate_headroom = lambda: 0.0      # just after a 429
    for _ in range(3):
        rig.advance(0.5)
        rig.frame()
        rig.tick()
    assert not rig.switch("k8_cancel")["tripped"] and rig.venue.orders
    rig.advance(4.0)
    rig.frame()
    rig.tick()
    assert rig.switch("k8_cancel")["tripped"] and rig.venue.orders == []
    rig.assert_held(ticks=2)
    rig.venue.rate_headroom = lambda: 0.07
    rig.advance(0.5)
    rig.frame()
    rig.tick()
    assert rig.switch("k8_cancel")["tripped"], "cleared inside the hysteresis band"
    rig.venue.rate_headroom = lambda: 0.12
    rig.advance(0.5)
    rig.frame()
    rig.tick()
    assert not rig.switch("k8_cancel")["tripped"] and rig.venue.orders
