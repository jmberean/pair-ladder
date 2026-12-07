"""The probe refuses touch-priced checks against a stale or extreme book (Dec 6 freeze)."""
import time

from venues.pm_us.books import VenueBooks
from venues.pm_us.probe import _fresh_top


def _books(age_s: float, bid: float = 0.45, ask: float = 0.47) -> VenueBooks:
    b = VenueBooks()
    b.on_frame(int((time.time() - age_s) * 1000), {"marketData": {
        "marketSlug": "s", "bids": [{"px": {"value": f"{bid}"}, "qty": "10"}],
        "offers": [{"px": {"value": f"{ask}"}, "qty": "10"}]}})
    return b


def test_fresh_book_passes():
    assert _fresh_top(_books(0.2), "s", 3.0) == (0.45, 0.47, None)


def test_stale_or_missing_book_is_refused():
    assert _fresh_top(_books(10.0), "s", 3.0)[2].startswith("stale book")
    assert _fresh_top(VenueBooks(), "s", 3.0)[2].startswith("stale book")


def test_trade_with_no_book_update_is_refused():
    b = _books(2.5)                               # book frame 2.5 s old: within 3 s
    b.on_frame(int((time.time() - 1.5) * 1000), {"trade": {"marketSlug": "s"}})
    assert _fresh_top(b, "s", 3.0)[2] == "stale book (trade print with no book update)"


def test_extreme_book_is_refused():
    assert "unsuitable" in _fresh_top(_books(0.2, bid=0.02, ask=0.03), "s", 3.0)[2]
