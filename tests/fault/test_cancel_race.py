"""Fault drill (2026-12-08, W4-4 and W4-5): a cancel races a partial fill.

The bid is two lots. The venue fills one, our cancel lands, and the venue's terminal private
frame (CANCELED, cumQuantity 1 of 2) arrives 6 ms after the cancel ack. The app must book exactly
the one lot, once, drop the cancelled order at once (so the bid side quotes again without a
read), and keep the positions and kill switch 9 clean. A repeated frame books nothing more."""

from __future__ import annotations

import asyncio
import json

from strategy.live.params import LiveParams

K9 = "k9_reconciliation"


def test_cancel_racing_a_partial_fill_books_one_lot_once_and_frees_the_side(rigs):
    rig = rigs(params=LiveParams(size=2.0))
    rig.quote()
    slug = rig.slug()
    oid = rig.venue.orders[0]["id"]
    assert rig.app.orders[oid].qty == 2.0
    rig.venue.partial(oid, 1.0)                       # one lot fills; the other rests
    asyncio.run(rig.app._cancel(oid, "requote"))      # the cancel lands on the rest
    assert rig.app.orders[oid].cancel_acked is not None
    rig.advance(0.006)
    terminal = json.dumps({"order": {"id": oid, "state": "ORDER_STATE_CANCELED",
                                     "cumQuantity": "1"}})
    rig.app.on_private_frame(rig.now, terminal)
    # booked and dropped at once: no read, and the side is no longer held by the cancel
    assert oid not in rig.app.orders
    assert rig.app.stats["fills"] == 1
    assert rig.app.fills[-1].qty == 1.0 and rig.app.fills[-1].slug == slug
    assert rig.app.q.get(slug, 0.0) == 0.0           # the positions read has not run yet

    sent = len(rig.venue.attempts)
    rig.frame()
    rig.tick()                                        # the next loop reads the venue and quotes
    bids = [a for a in rig.venue.attempts[sent:] if a["intent"] == "ORDER_INTENT_BUY_LONG"]
    assert len(bids) == 1                            # the bid side is free again
    assert rig.app.q[slug] == 1.0
    assert rig.app.stats["fills"] == 1 and rig.app.stats["mismatches"] == 0
    assert rig.switch(K9)["state"] == "armed"

    rig.app.on_private_frame(rig.now, terminal)      # the venue repeats its frame
    rig.advance(0.1)
    rig.frame()
    rig.tick(3)
    assert rig.app.stats["fills"] == 1               # booked once
    assert rig.app.q[slug] == 1.0 and rig.app.stats["mismatches"] == 0
    assert rig.switch(K9)["state"] == "armed"
