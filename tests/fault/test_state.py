"""Drills for state faults: reconciliation, the cash model, rule changes, the clock and the
nowcast. Each one drives the loop through ticks on the injected clock."""

import asyncio
import contextlib

import pytest

from metadata.monitor import extract_rule_snapshot, snapshot_regime_id
from tests.fault.conftest import BASE, STEP, start_for
from venues.pm_us.client import ApiError

RECON_RACE = (
    "BUG: the reconcile reads open orders, then positions, then balances as separate calls. "
    "A fill that lands between those reads is seen as a position mismatch and freezes "
    "quoting (kill switch 9) until a manual reset, though the next reconcile would have "
    "booked it cleanly.")
CASH_RACE = (
    "BUG: a fill that lands between the open-order read and the balance read of one "
    "reconcile moves the venue balance before the cash model has booked the fill, so the "
    "balance reads as unexplained and kill switch 11 latches, though the fill is real and "
    "the next reconcile would have booked it.")


def stray(rig, px: float = 0.30) -> None:
    """An order a crashed earlier run left on the venue: this run does not track it."""
    oid = "stray"
    rig.venue.orders.append({
        "id": oid, "marketSlug": rig.slug(), "intent": "ORDER_INTENT_BUY_LONG",
        "price": {"value": f"{px:.2f}", "currency": "USD"}, "quantity": 1.0,
        "leavesQuantity": 1.0, "postOnly": True, "tif": "TIME_IN_FORCE_GOOD_TILL_CANCEL",
        "gtt": None})
    rig.venue.docs[oid] = {"id": oid, "state": "ORDER_STATE_NEW", "cumQuantity": "0"}


def test_k9_a_position_mismatch_cancels_freezes_and_waits_for_a_manual_reset(rigs):
    """Kill switch #9 (reconciliation mismatch): the venue shows a fill this run never saw.
    Every quote is cancelled, the book is frozen and nothing is sent. The freeze holds after
    the books agree again, and only the manual reset lets quoting resume. (The window starts
    early so the delta rule still lets a quote up late in the drill.)"""
    rig = rigs(at=BASE + 5)
    rig.quote()
    px = float(rig.venue.orders[0]["price"]["value"])
    oid = rig.venue.orders[0]["id"]
    # the order leaves the book with no fill on it, yet the position and cash show one
    rig.venue._cancel(oid)
    rig.venue.pos[rig.slug()] = 1.0
    rig.venue.cash -= px
    rig.advance(60.5)                     # positions are due
    rig.frame()
    rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"
    assert rig.app.stats["mismatches"] == 1 and rig.app.q[rig.slug()] == 1.0
    assert rig.venue.orders == []
    assert rig.app.snapshot()["recon_frozen"]["reason"].startswith("position mismatch")
    rig.assert_held(ticks=3)
    rig.advance(60.0)                     # books agree now; still frozen, no auto resume
    rig.frame()
    rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched" and rig.venue.orders == []
    rig.app.reset_recon_freeze(approved_by="drill", note="venue checked")
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    # the reset's reconcile is clean: the books agree with the venue and nothing is halted.
    # (The app is long 1 here and the bid sits above fair, so the exit manager may act; that
    # is the normal rule, not a freeze.)
    assert not rig.switch("k9_reconciliation")["tripped"]
    assert rig.app.q[rig.slug()] == 1.0 and rig.app.decision.halt is None


def test_k9_an_untracked_venue_order_is_swept_and_freezes_until_reset(rig):
    """Kill switch #9 (orphan open order): an order from an earlier run is on the venue. The
    reconcile freezes quoting, the sweep cancels the stray and our own quote, and quoting
    resumes only after the manual reset."""
    rig.quote()
    stray(rig)
    rig.advance(5.1)
    rig.frame()
    rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"
    assert "did not place" in rig.app.snapshot()["recon_frozen"]["reason"]
    assert rig.venue.orders == []
    rig.assert_held(ticks=3)
    rig.app.reset_recon_freeze(approved_by="drill")
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=RECON_RACE)
def test_k9_a_fill_landing_between_reads_of_one_reconcile_is_not_a_mismatch(rig):
    """Kill switch #9 (reconciliation): a fill that the venue books between our open-order
    read and our positions read is picked up by the next reconcile, not frozen on."""
    rig.quote()
    oid = rig.venue.orders[0]["id"]
    rig.advance(60.5)                     # this reconcile reads open orders, then positions
    rig.venue.hooks["positions"] = lambda: rig.venue.fill(oid)
    rig.frame()
    rig.tick()
    assert not rig.switch("k9_reconciliation")["tripped"], rig.app.recent[-1]
    rig.advance(5.1)
    rig.frame()
    rig.tick()
    assert rig.app.q[rig.slug()] == 1.0 and rig.app.stats["fills"] == 1


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "BUG: _settlements runs before the kill switches and does not catch ApiError. A failed "
    "settlement lookup (a 5xx, or a 404 on a finished window) raises out of tick, so that "
    "loop runs no kill switch, halt or cancel, and the quotes stay up through it."))
def test_a_failed_settlement_lookup_does_not_skip_the_halts_on_its_loop(rig):
    """Kill switch #1 (stale book) must still cancel when a settlement lookup fails on the
    same loop: a finished window that cannot be read must not stop the loop's own checks."""
    rig.quote()
    old = rig.slug()
    end = start_for(old) + STEP
    rig.clock[0] = end + 1.0
    rig.frame()
    rig.tick()                            # the window rolls; the old one settles at end + 20
    rig.clock[0] = end + 4.0
    rig.frame()
    rig.tick()                            # quotes on the new window, open 3 s
    assert rig.venue.orders, rig.app.decision.reason
    rig.venue.unlisted.add(old)           # the finished window cannot be read
    rig.clock[0] = end + 21.0             # no book frame since end + 4: stale
    with contextlib.suppress(ApiError):
        rig.tick()
    assert rig.venue.orders == [], "a stale book left its quotes up"


RECON_DOUBLE = (
    "BUG: a false position-mismatch freeze books the fill as a ghost at our last price, but "
    "the order that filled stays on the tracked list. After the manual reset the next "
    "reconcile books the same fill again and re-latches kill switch 9 (fills 2, mismatches 2, "
    "venue position +1 with the cash model off by 0.66).")


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=RECON_DOUBLE)
def test_k9_after_a_freeze_and_reset_a_fill_is_not_booked_twice(rig):
    """Kill switch #9 (reconciliation), the consequence of a fill that lands between reads:
    once the operator resets the freeze, the books should agree and stay agreed."""
    rig.quote()
    oid = rig.venue.orders[0]["id"]
    rig.advance(60.5)
    rig.venue.hooks["positions"] = lambda: rig.venue.fill(oid)   # the race
    rig.frame()
    rig.tick()
    rig.app.reset_recon_freeze(approved_by="drill", note="venue checked")
    rig.advance(5.1)
    rig.frame()
    rig.tick()
    assert rig.app.stats["fills"] == 1, rig.app.stats
    assert not rig.switch("k9_reconciliation")["tripped"], rig.app.recon_mismatch


def test_k11_an_unexplained_withdrawal_halts_until_a_manual_reset(rig):
    """Kill switch #11 (unexplained balance change): cash leaves the account with no fill
    or payout behind it. Quoting halts, every quote is cancelled and nothing is sent. Only
    the manual reset re-anchors the cash model and lets quoting resume."""
    rig.quote()
    rig.venue.cash -= 5.0
    rig.advance(61.0)                     # the balance is read on its 60 s cadence
    rig.frame()
    rig.tick()
    assert rig.switch("k11_balance")["state"] == "latched"
    snap = rig.app.snapshot()
    assert snap["cash_status"] == "unexplained" and snap["cash_diff"] == pytest.approx(-5.0)
    assert rig.venue.orders == []
    rig.assert_held(ticks=3)
    rig.app.reset_balance_halt(approved_by="drill", note="checked venue")
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k11_balance")["tripped"]
    assert rig.venue.orders, rig.app.decision.reason


def test_k11_a_settlement_payout_the_venue_posts_late_is_pending_not_unexplained(rig):
    """Kill switch #11 must not trip on a legitimate settlement: the window resolves Up with
    us long one contract, and the venue credits the payout about a minute later (plan 7.8).
    Inside the posting lag the balance reads as pending; once it posts, it is explained."""
    rig.quote()
    old = rig.slug()
    rig.venue.fill(rig.venue.orders[0]["id"])
    rig.advance(5.1)
    rig.frame(bid=0.60, ask=0.62)         # below our fair value, so no exit takes the spread
    rig.tick()
    assert rig.app.q[old] == 1.0 and rig.app.cashm.last.status == "explained"
    assert rig.app.stats["exits"] == 0

    end = start_for(old, rig.now) + STEP
    rig.clock[0] = end + 1.0
    rig.frame()
    rig.tick()                            # the window rolls; the old one is not due yet
    rig.clock[0] = end + 21.0
    rig.venue.settle(old, up_won=True, lag=True)   # position closed; credit not yet posted
    rig.frame()
    rig.tick()                            # _settlements books the payout
    assert rig.app.results and rig.app.results[-1]["slug"] == old
    assert rig.app.results[-1]["up_won"] is True
    rig.advance(61.0)                     # the balance is read again, before the venue posts
    rig.frame()
    rig.tick()
    assert rig.app.cashm.last.status == "pending", rig.app.cashm.last
    assert not rig.switch("k11_balance")["tripped"]
    rig.venue.post_cash()
    rig.advance(61.0)
    rig.frame()
    rig.tick()
    assert rig.app.cashm.last.status == "explained"
    assert not rig.switch("k11_balance")["tripped"]


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=CASH_RACE)
def test_k11_a_fill_landing_between_the_order_and_balance_reads_is_not_unexplained(rig):
    """Kill switch #11 (unexplained balance): a fill that lands between the open-order read
    and the balance read of one reconcile is booked by the next reconcile; it does not halt
    quoting in the meantime."""
    rig.quote()
    oid = rig.venue.orders[0]["id"]
    rig.advance(61.0)                     # the balance is due in this reconcile
    rig.venue.hooks["balances"] = lambda: rig.venue.fill(oid)
    rig.frame()
    rig.tick()
    assert not rig.switch("k11_balance")["tripped"], rig.app.snapshot()["cash_diff"]


def test_k4_rule_change_cancels_pauses_and_waits_for_approval_of_the_seen_regime(rig):
    """Kill switch #4 (metadata or rules change): a window whose tick size and fee differ
    from the approved rules cancels every order and pauses the product. The rules going back
    does not clear it; only an approval for the regime the operator saw does."""
    cut = BASE + 600
    rig.venue.rules_at = lambda start: (0.001, 0.0695) if cut <= start < cut + 600 \
        else (0.01, 0.11)
    rig.quote()
    rig.advance(310.0)                    # the next window, same rules
    rig.frame()
    rig.tick()
    assert rig.venue.orders and not rig.app.snapshot()["rule_paused"]
    rig.advance(300.0)                    # the window whose rules changed
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and rig.app.snapshot()["rule_paused"] is True
    assert rig.app.decision.reason.startswith("rule change paused")
    rig.assert_held(ticks=3)
    rig.advance(300.0)                    # the rules are back, but kill switch 4 stays latched
    rig.frame()
    rig.tick()
    assert rig.app.rule_monitor.is_paused("btc-5m") and rig.venue.orders == []
    with pytest.raises(ValueError, match="expected regime"):
        rig.app.approve_rule_change("drill", expected_regime_id="not-the-regime")
    assert rig.app.rule_monitor.is_paused("btc-5m")
    doc = asyncio.run(rig.venue.market(rig.slug()))
    rid = snapshot_regime_id(extract_rule_snapshot(doc, venue="us"))
    rig.app.approve_rule_change("drill", note="restored rules", market=doc,
                                expected_regime_id=rid)
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.app.rule_monitor.is_paused("btc-5m")
    assert rig.venue.orders, rig.app.decision.reason


def test_k12_clock_offset_over_5ms_cancels_everything_and_clears_within_the_limit(rig):
    """Kill switch #12 (clock offset above 5 ms): the NTP offset goes over the limit, every
    quote is cancelled and nothing is sent. Back inside the limit, quoting resumes."""
    rig.quote()
    rig.app.clock_probe = lambda: (6.2, 0.1)
    rig.probe()
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and "k12_clock" in (rig.app.decision.halt or "")
    k12 = rig.switch("k12_clock")
    assert k12["tripped"] and "6.20 ms" in k12["detail"]
    rig.assert_held(ticks=3)
    rig.app.clock_probe = lambda: (4.9, 0.1)
    rig.probe()
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k12_clock")["tripped"] and rig.venue.orders


def _dead_probe():
    raise OSError("no route to the time server")


def test_k12_a_failed_probe_keeps_the_last_reading_and_is_logged(rig):
    """Kill switch #12 (clock offset), failed NTP probe: the probe raises. The failure is
    counted and logged, the last good reading (0.0 ms) stays in force and quoting carries on.
    The reading's age is not checked (see the xfail below)."""
    rig.quote()
    rig.app.clock_probe = _dead_probe
    rig.probe()
    assert rig.app.stats["clock_failed"] == 1 and rig.app.clock_offset_ms == 0.0
    assert any(e["kind"] == "clock_probe_failed" for e in rig.app.recent)
    assert not rig.switch("k12_clock")["tripped"]
    for _ in range(2):
        rig.advance(0.2)
        rig.frame()
        rig.tick()
    assert rig.venue.orders, "the quote should stay up on the kept reading"


def test_k12_a_clock_never_read_halts_quoting(rigs):
    """Kill switch #12 (clock offset not measured): with no reading at all, the switch trips
    and nothing is quoted until the first successful probe."""
    rig = rigs(probe=_dead_probe, probe_now=False)
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and "k12_clock" in (rig.app.decision.halt or "")
    assert rig.switch("k12_clock")["detail"] == "clock offset not measured yet"
    rig.app.clock_probe = lambda: (0.0, 0.1)
    rig.probe()
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k12_clock")["tripped"] and rig.venue.orders


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=(
    "BUG: kill switch 12 has no age limit on its reading. A failed probe keeps the last "
    "offset in force indefinitely, so a clock unverified for four minutes still passes the "
    "5 ms check, while a clock never read at all halts quoting."))
def test_k12_a_reading_not_refreshed_for_minutes_stops_counting_as_within_limit(rig):
    """Kill switch #12 (clock offset), probes failing for minutes: an offset that has not
    been measured for several probe intervals should not pass the check on its own."""
    rig.quote()
    rig.app.clock_probe = _dead_probe
    for _ in range(4):
        rig.advance(61.0)
        rig.probe()
        rig.frame()
        rig.tick()
    assert rig.switch("k12_clock")["tripped"], "a 4 minute old offset still passes"


def test_k3_nowcast_residual_over_2bp_cancels_everything_and_clears(rig):
    """Kill switch #3 (nowcast residual above 2 bp on the last prints): every quote is
    cancelled and nothing is sent while it stands. It clears by itself when the residuals
    fall back."""
    rig.quote()
    rig.feed.resid = [0.1, 2.5, 0.1]
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert rig.venue.orders == [] and "k3_nowcast" in (rig.app.decision.halt or "")
    k3 = rig.switch("k3_nowcast")
    assert k3["tripped"] and "2.50 bp" in k3["detail"]
    rig.assert_held(ticks=3)
    rig.feed.resid = [0.1, -0.1, 0.1]
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k3_nowcast")["tripped"] and rig.venue.orders


def test_k3_a_residual_between_1_and_2_bp_widens_without_cancelling(rig):
    """Kill switch #3 (nowcast, the 1 bp quote rule): a residual of 1.5 bp is not a trip. The
    quotes stay up and the half-spread widens by delta times the residual sd (plan 7.3)."""
    rig.quote()
    h0 = rig.app.decision.h
    rig.feed.resid = [1.5, 0.1, 0.1]
    rig.advance(0.2)
    rig.frame()
    rig.tick()
    assert not rig.switch("k3_nowcast")["tripped"]
    assert rig.venue.orders and rig.app.decision.reason is None
    assert rig.app.decision.h >= h0 - 1e-12, "a residual over 1 bp must not narrow the quote"
