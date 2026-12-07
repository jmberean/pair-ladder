"""Drills for fills the venue takes back (kill switch 10) and for a ghost fill that a freeze
books (kill switch 9's booking, B5: once, across the reset)."""

import pytest

K10 = "k10_fill_busted"


def test_k10_a_part_fill_the_venue_takes_back_is_reversed_latched_and_quoting_goes_on(rig):
    """Kill switch #10 (fill busted or adjusted; plan 7.6: reconcile and alert, manual review).
    The venue fills half of our bid, then takes that half back. The books reverse the fill's
    position and cash, so the position and the balance agree with the venue and nothing freezes.
    The switch latches for review and does not halt quoting; the review clears it."""
    rig.quote()
    slug, oid = rig.slug(), rig.venue.orders[0]["id"]
    book = dict(bid=0.65, ask=0.80)     # our bid keeps resting; no exit takes the spread
    rig.venue.partial(oid, 0.5)
    rig.advance(5.1)
    rig.frame(**book)
    rig.tick()
    assert rig.app.q[slug] == 0.5 and rig.app.stats["fills"] == 1
    rig.venue.bust(oid, 0.5)
    rig.advance(5.1)
    rig.frame(**book)
    rig.tick()
    k10 = rig.switch(K10)
    assert k10["state"] == "latched" and "fill busted" in k10["detail"], k10
    assert rig.app.stats["busts"] == 1
    assert rig.app.q.get(slug, 0.0) == 0.0 == rig.venue.pos.get(slug, 0.0)
    assert rig.app.cashm.last.status == "explained"
    assert not rig.switch("k9_reconciliation")["tripped"]
    assert not rig.switch("k11_balance")["tripped"]
    assert rig.venue.orders, rig.app.decision.reason        # alert only: no halt
    assert rig.app.decision.halt is None
    rig.app.reset_bust_halt(approved_by="drill", note="reviewed")
    assert not rig.switch(K10)["tripped"]
    with pytest.raises(ValueError, match="no fill-bust review"):
        rig.app.reset_bust_halt(approved_by="drill")


def test_k9_a_ghost_fill_is_booked_once_and_not_again_after_the_reset(rig):
    """Kill switch #9 (reconciliation), B5: a position the venue shows and no order explains
    (a manual fill) freezes quoting and is booked once as a ghost at our last price. After the
    operator's reset, the next reconcile agrees with the venue and books nothing again."""
    rig.quote()
    px = float(rig.venue.orders[0]["price"]["value"])
    slug = rig.slug()
    rig.venue.pos[slug] = 1.0                        # a fill this run never placed
    rig.venue.cash -= px
    rig.advance(60.5)
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    assert rig.switch("k9_reconciliation")["state"] == "latched"
    assert rig.app.stats["fills"] == 1 and rig.app.q[slug] == 1.0
    rig.app.reset_recon_freeze(approved_by="drill", note="venue checked")
    rig.advance(0.2)
    rig.frame(bid=0.60, ask=0.62)
    rig.tick()
    assert not rig.switch("k9_reconciliation")["tripped"], rig.app.recon_mismatch
    assert rig.app.stats["fills"] == 1 and rig.app.q[slug] == 1.0
    assert rig.app.cashm.last.status == "explained"
