from decimal import Decimal

from recorder.books import mirror_mismatches, parse_book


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
