"""Fill rule and queue model of scripts/replay_alt_quotes.py on hand-made books and tapes."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from strategy.live.params import LiveParams
from venues.pm_us.books import Book

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "replay_alt_quotes.py"
_spec = importlib.util.spec_from_file_location("replay_alt_quotes", _PATH)
ra = importlib.util.module_from_spec(_spec)
sys.modules["replay_alt_quotes"] = ra
_spec.loader.exec_module(ra)


def _window(frames, prints, credit, p=None):
    """A window over `frames` (t_ms, bids, asks) with `prints` (ts, px, qty), open all along."""
    p = p or LiveParams(asset="xrp", horizon="5m", stop_quoting_s=60.0)
    ft = [t for t, _, _ in frames]
    fb = [Book(tuple(b), tuple(a), t / 1000.0) for t, b, a in frames]
    fo = [True] * len(frames)
    w = ra.Window("test", 0, 300_000, 0.01, p, ft, fo, fb, 0, len(frames),
                  [t for t, _, _ in prints], [x for _, x, _ in prints],
                  [q for _, _, q in prints], credit)
    return w


def test_strict_fill_needs_more_than_the_queue_at_our_price():
    # bid 0.40 with 5 ahead; a print before live does not count; 4 then 2 at 0.40 is 6 > 5
    book = ((0.40, 5.0),), ((0.42, 3.0),)
    w = _window([(1000, *book)], [(1020, 0.40, 10.0), (1100, 0.40, 4.0), (1200, 0.40, 2.0)],
                credit=0.0)
    w.advance(1000)
    w._place("bid", 0.40, 1000, 0.41, Book(*book, 1.0))
    o = w.slot["bid"]
    assert o.live_ms == 1035 and o.queue == 5.0
    w.advance(1300)
    assert o.filled_ms == 1200 and not o.through
    assert w.q == 1.0


def test_print_through_our_price_fills_whatever_the_queue():
    book = ((0.40, 50.0),), ((0.42, 3.0),)
    w = _window([(1000, *book)], [(1100, 0.39, 1.0)], credit=0.0)
    w.advance(1000)
    w._place("bid", 0.40, 1000, 0.41, Book(*book, 1.0))
    w.advance(1200)
    o = w.fills[0]
    assert o.through and o.filled_ms == 1100 and w.q == 1.0


def test_cancel_lands_65_ms_later_and_prints_before_it_still_fill():
    book = ((0.40, 0.0),), ((0.42, 3.0),)
    w = _window([(1000, *book)], [(1050, 0.40, 1.0), (1080, 0.40, 1.0)], credit=0.0)
    w.advance(1000)
    w._place("bid", 0.40, 1000, 0.41, Book(*book, 1.0))
    w._cancel(w.slot["bid"], 1040)                     # cancel decided at 1040, lands at 1105
    assert w.slot["bid"].dead_ms == 1105
    w.advance(1200)
    assert w.fills and w.fills[0].filled_ms == 1050    # 1050 is inside the live window
    # a second order cancelled at 1040 does not fill on a print at 1110
    w2 = _window([(1000, *book)], [(1110, 0.40, 1.0)], credit=0.0)
    w2.advance(1000)
    w2._place("bid", 0.40, 1000, 0.41, Book(*book, 1.0))
    w2._cancel(w2.slot["bid"], 1040)
    w2.advance(1200)
    assert not w2.fills


def test_half_credit_lowers_the_queue_by_half_of_an_unexplained_drop():
    # ask 0.78 with 79 displayed at our price; it falls to 6 with no T&S at 0.78 in between.
    # Strict keeps the queue at 79. Half credit moves it to 79 - 0.5 x 73 = 42.5, so 43 lots of
    # prints at 0.78 fill us (cum 43 > 42.5) where strict would not.
    big = ((0.76, 10.0),), ((0.78, 79.0),)
    small = ((0.76, 10.0),), ((0.78, 6.0),)
    frames = [(1000, *big), (1040, *big), (1100, *small)]
    prints = [(1200, 0.78, 42.0), (1300, 0.78, 1.0)]
    for credit, filled in ((0.5, 1300), (0.0, None)):
        w = _window(frames, prints, credit=credit)
        w.advance(1000)
        w._place("ask", 0.78, 1000, 0.77, Book(*big, 1.0))
        w.advance(1400)
        got = w.fills[0].filled_ms if w.fills else None
        assert got == filled, (credit, got)


def test_live_params_take_the_1h_overlay_on_top_of_the_alt_block():
    p5 = ra.live_params("xrp-5m", None)
    p1h = ra.live_params("xrp-1h", None)
    assert p5.asset == "xrp" and p5.stop_quoting_s == 60.0 and p5.horizon == "5m"
    assert p1h.stop_quoting_s == 120.0 and p1h.max_abs_moneyness == 0.30
    assert p1h.min_abs_moneyness == 0.0 and p1h.q_max == 5.0
