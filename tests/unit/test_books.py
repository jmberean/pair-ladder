from decimal import Decimal

import pytest

from recorder.books import mirror_mismatches, parse_book
from venues.pm_us.books import VenueBooks


def raw(asset, bids, asks):
    return {"asset_id": asset, "timestamp": "1000", "hash": "h",
            "bids": [{"price": p, "size": s} for p, s in bids],
            "asks": [{"price": p, "size": s} for p, s in asks], "tick_size": "0.01"}


# Venue order: bids ascending, asks descending (best last).
UP = raw("u", [("0.01", "100"), ("0.33", "601.8")], [("0.99", "50"), ("0.34", "306.5")])
DOWN = raw("d", [("0.01", "50"), ("0.66", "306.5")], [("0.99", "100"), ("0.67", "601.8")])


def test_parse_book_sorts_best_first():
    b = parse_book(UP)
    assert b.bids[0] == (Decimal("0.33"), Decimal("601.8"))
    assert b.asks[0] == (Decimal("0.34"), Decimal("306.5"))


def test_mirror_ok_and_detects_mismatch():
    assert mirror_mismatches(parse_book(UP), parse_book(DOWN), 10) == 0
    bad = raw("d", [("0.01", "50"), ("0.66", "300")], [("0.99", "100"), ("0.67", "601.8")])
    assert mirror_mismatches(parse_book(UP), parse_book(bad), 10) == 1


# ---- venues.pm_us.books: mid history for markouts (B3) ------------------------------------

def md_frame(slug: str, bid: str | None, ask: str | None) -> dict:
    """A venue market-data frame; a missing side makes the book one-sided."""
    return {"marketData": {
        "marketSlug": slug,
        "bids": [{"px": {"value": bid}, "qty": "10"}] if bid else [],
        "offers": [{"px": {"value": ask}, "qty": "10"}] if ask else [],
        "state": "MARKET_STATE_OPEN"}}


def test_mid_at_before_the_first_frame_is_none():
    vb = VenueBooks()
    assert vb.mid_at("s", 5.0) is None
    vb.on_frame(10_000, md_frame("s", "0.40", "0.50"))
    assert vb.mid_at("s", 9.999) is None


def test_mid_at_between_frames_returns_the_earlier_frame():
    vb = VenueBooks()
    vb.on_frame(1_000, md_frame("s", "0.40", "0.50"))   # mid 0.45 at t=1
    vb.on_frame(3_000, md_frame("s", "0.60", "0.70"))   # mid 0.65 at t=3
    assert vb.mid_at("s", 2.5) == (pytest.approx(0.45), 1.0)
    assert vb.mid_at("s", 3.5) == (pytest.approx(0.65), 3.0)


def test_mid_at_exactly_a_frame_time_returns_that_frame():
    vb = VenueBooks()
    vb.on_frame(1_000, md_frame("s", "0.40", "0.50"))
    vb.on_frame(3_000, md_frame("s", "0.60", "0.70"))
    assert vb.mid_at("s", 3.0) == (pytest.approx(0.65), 3.0)
    assert vb.mid_at("s", 1.0) == (pytest.approx(0.45), 1.0)


def test_mid_at_a_one_sided_frame_is_none_even_with_an_earlier_two_sided_one():
    vb = VenueBooks()
    vb.on_frame(1_000, md_frame("s", "0.40", "0.50"))
    vb.on_frame(2_000, md_frame("s", "0.40", None))      # no offer: no mid
    assert vb.mid_at("s", 1.5) == (pytest.approx(0.45), 1.0)
    assert vb.mid_at("s", 2.5) is None
    assert vb.mid_at("s", 2.0) is None


def test_mid_at_is_per_slug():
    vb = VenueBooks()
    vb.on_frame(1_000, md_frame("a", "0.40", "0.50"))
    assert vb.mid_at("b", 5.0) is None


def test_mid_history_trims_the_oldest_frames():
    vb = VenueBooks(mid_history=3)
    for i, px in enumerate(["0.10", "0.20", "0.30", "0.40", "0.50"]):
        vb.on_frame(1_000 * (i + 1), md_frame("s", px, px))   # mid == bid, t = i+1
    assert len(vb.mids["s"]) == 3
    assert vb.mid_at("s", 1.5) is None                      # t=1 and t=2 were trimmed
    assert vb.mid_at("s", 2.5) is None
    assert vb.mid_at("s", 3.5) == (pytest.approx(0.30), 3.0)  # oldest kept frame
    assert vb.mid_at("s", 4.0) == (pytest.approx(0.40), 4.0)
    assert vb.mid_at("s", 9.0) == (pytest.approx(0.50), 5.0)


def test_a_late_frame_is_inserted_in_time_order():
    vb = VenueBooks()
    vb.on_frame(1_000, md_frame("s", "0.10", "0.10"))
    vb.on_frame(3_000, md_frame("s", "0.30", "0.30"))
    vb.on_frame(2_000, md_frame("s", "0.20", "0.20"))    # received after t=3 but stamped t=2
    assert vb.mid_at("s", 2.5) == (pytest.approx(0.20), 2.0)
    assert vb.mid_at("s", 3.0) == (pytest.approx(0.30), 3.0)


def test_a_late_frame_into_a_full_history_keeps_the_newest_entries():
    vb = VenueBooks(mid_history=3)
    for t, px in [(1_000, "0.10"), (2_000, "0.20"), (3_000, "0.30")]:
        vb.on_frame(t, md_frame("s", px, px))
    vb.on_frame(500, md_frame("s", "0.05", "0.05"))       # older than all three: dropped
    assert [t for t, _ in vb.mids["s"]] == [1.0, 2.0, 3.0]
    vb.on_frame(2_500, md_frame("s", "0.25", "0.25"))     # inside: the oldest (t=1) goes
    assert [t for t, _ in vb.mids["s"]] == [2.0, 2.5, 3.0]


def test_mid_history_must_hold_at_least_one_frame():
    with pytest.raises(ValueError):
        VenueBooks(mid_history=0)
