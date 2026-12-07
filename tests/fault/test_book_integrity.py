"""Drills for book integrity (kill switch 2, plan 7.1 and 7.6).

The markets stream carries no sequence numbers and no deltas: every frame is the whole book
(VenueBooks replaces it). So a gap in the stream cannot be seen as a sequence gap. The resync
that exists is therefore staleness (a book older than book_stale_s cancels the quotes) and the
next full frame, which replaces the book whole. A late frame older than the newest one for its
market is dropped by the stream's dedupe (FrameDedupe). These drills cover those. (VERIFY: the
venue's own sequencing, if any, is not on the wire we record.)"""

from venues.pm_us.ws import STALE, FrameDedupe


def test_k2_a_gap_cancels_and_the_next_full_frame_replaces_the_whole_book(rig):
    """Kill switch #2 (book gap, resync): a gap of 1.5 s with no frames cancels the quotes. The
    first full frame after the gap replaces the book whole: the level that was bid before the
    gap is gone from the book. Quoting resumes once the feed has been healthy for 5 s."""
    rig.quote()
    rig.advance(1.5)
    rig.tick()
    assert rig.venue.orders == [] and "venue book" in rig.app.decision.reason
    rig.frame(bid=0.70, ask=0.72)                              # the resync frame
    book = rig.books.get(rig.slug())
    assert [p for p, _ in book.bids] == [0.70] and [p for p, _ in book.asks] == [0.72]
    rig.tick()
    assert rig.venue.orders == [], "quoted on the first fresh frame"
    rig.advance(5.1)
    rig.frame(bid=0.70, ask=0.72)
    rig.tick()
    assert rig.venue.orders, rig.app.decision.reason
    assert all(float(o["price"]["value"]) < 0.72 for o in rig.venue.orders)


def test_k2_a_late_frame_older_than_the_newest_is_dropped_by_the_stream(rig):
    """Kill switch #2, out-of-order frames: a copy of an older book that arrives after a newer
    one (by the venue's transaction time) is dropped, so it cannot put the old book back."""
    dedupe = FrameDedupe()
    def frame(t: str) -> dict:
        return {"marketData": {"marketSlug": rig.slug(), "transactTime": t,
                               "state": "MARKET_STATE_OPEN", "bids": [], "offers": []}}
    new = frame("2026-11-29T10:11:40.000000000Z")
    old = frame("2026-11-29T10:11:39.000000000Z")
    assert dedupe.offer(0, 1, new) == "forward"
    assert dedupe.offer(1, 2, old) == STALE
