"""Shadow touch anchor (audit P4): hypothetical quotes at the best bid and ask, no money at risk.

The touch anchor is read from the book inside ShadowBook. These tests pin its placement, the
queue and latency rules it shares with the other anchors, one-sided books, the touch=False
flag (which must reproduce the ladder as it was before the anchor existed), and the shape of
its fill records and markouts.
"""

from __future__ import annotations

import pytest

from strategy.live import kpi
from strategy.live.research import TOUCH, ShadowBook
from venues.pm_us.books import Book

TWO_SIDED = Book(((0.40, 50.0), (0.39, 20.0)), ((0.42, 30.0), (0.43, 10.0)), 0.0)


def _book(bids, asks) -> Book:
    return Book(tuple(bids), tuple(asks), 0.0)


def _touch(sb: ShadowBook) -> dict[tuple, float]:
    return {k: o.price for k, o in sb.orders.items() if k[0] == TOUCH}


def test_two_sided_book_places_touch_quotes_at_best_bid_and_best_ask():
    assert ShadowBook([1.0]).touch is True  # on by default
    sb = ShadowBook([1.0], offsets=(1,), latency_s=0.0)
    sb.step(0.0, "slug", 300.0, {}, TWO_SIDED, "none")
    prices = _touch(sb)
    # offset 0 is at the touch; the configured offset 1 lies one tick behind it
    assert set(prices) == {
        (TOUCH, "bid", 0), (TOUCH, "bid", 1), (TOUCH, "ask", 0), (TOUCH, "ask", 1),
    }
    assert prices[(TOUCH, "bid", 0)] == pytest.approx(0.40)
    assert prices[(TOUCH, "bid", 1)] == pytest.approx(0.39)
    assert prices[(TOUCH, "ask", 0)] == pytest.approx(0.42)
    assert prices[(TOUCH, "ask", 1)] == pytest.approx(0.43)
    assert all(o.slug == "slug" and o.blocked == "none" for o in sb.orders.values())


def test_touch_requotes_when_the_best_bid_moves_and_the_old_episode_keeps_its_fills():
    sb = ShadowBook([1.0], offsets=(), latency_s=0.0)
    sb.step(0.0, "slug", 300.0, {}, _book([(0.40, 50.0)], [(0.42, 30.0)]), "none")
    sb.on_print("slug", 0.40, 60.0, False, 0.5)  # 50 ahead, 10 beyond: fills the 0.40 episode
    sb.step(1.0, "slug", 300.0, {}, _book([(0.41, 40.0)], [(0.42, 30.0)]), "none")
    assert _touch(sb)[(TOUCH, "bid", 0)] == pytest.approx(0.41)
    sb.on_print("slug", 0.40, 5.0, False, 2.0)  # below the new bid: fills the new episode only
    assert [f["price"] for f in sb.fills] == pytest.approx([0.40, 0.41])


def test_touch_fills_follow_the_queue_and_latency_rules():
    sb = ShadowBook([1.0], offsets=(), latency_s=0.15)
    sb.step(0.0, "slug", 300.0, {}, _book([(0.40, 50.0)], [(0.42, 30.0)]), "none")
    sb.on_print("slug", 0.39, 5.0, False, 0.1)  # before the quote is live: no fill
    assert sb.fills == []
    sb.step(0.2, "slug", 300.0, {}, _book([(0.40, 50.0)], [(0.42, 30.0)]), "none")
    sb.on_print("slug", 0.40, 30.0, False, 0.3)  # at our price, 50 ahead: queue 50 to 20
    assert sb.fills == []
    sb.on_print("slug", 0.40, 25.0, False, 0.35)  # 20 ahead consumed, 5 beyond: one contract
    assert [(f["anchor"], f["offset"], f["side"], f["qty"], f["t"]) for f in sb.fills] == [
        (TOUCH, 0, "bid", 1.0, 0.35),
    ]
    sb.on_print("slug", 0.39, 0.5, False, 0.4)  # through: more beyond, size 1 already filled
    assert len(sb.fills) == 1


def test_one_sided_book_places_only_the_side_it_has_and_an_emptied_side_ends():
    sb = ShadowBook([1.0], offsets=(1,), latency_s=0.0)
    sb.step(0.0, "slug", 300.0, {}, _book([(0.40, 50.0)], []), "none")
    assert len(_touch(sb)) == 2 and {k[1] for k in _touch(sb)} == {"bid"}
    sb.step(1.0, "slug", 300.0, {}, TWO_SIDED, "none")
    assert len(_touch(sb)) == 4
    sb.step(2.0, "slug", 300.0, {}, _book([], [(0.42, 30.0)]), "none")  # bids gone
    assert len(_touch(sb)) == 2 and {k[1] for k in _touch(sb)} == {"ask"}
    sb.on_print("slug", 0.40, 100.0, False, 3.0)  # would have hit the old bid touch
    assert sb.fills == []


def test_touch_off_reproduces_the_ladder_as_it_was_for_a_scripted_sequence():
    """Fills of the scripted run before the touch anchor existed (HEAD research.py)."""
    sb = _run(touch=False)
    assert not [k for k in sb.orders if k[0] == TOUCH]
    assert _fills(sb) == [
        ("sh1:1", "fair", "bid", 1, 1.0, 1.0, 0.4, 0.3, "A", "none"),
        ("sh1:2", "fair", "bid", 1, 2.0, 2.0, 0.4, 0.3, "A", "none"),
        ("sh2:1", "fair", "bid", 2, 1.0, 1.0, 0.39, 0.3, "A", "none"),
        ("sh2:2", "fair", "bid", 2, 2.0, 2.0, 0.39, 0.3, "A", "none"),
        ("sh5:1", "reservation", "bid", 1, 1.0, 1.0, 0.39, 0.3, "A", "none"),
        ("sh5:2", "reservation", "bid", 1, 2.0, 2.0, 0.39, 0.3, "A", "none"),
        ("sh7:1", "reservation", "ask", 1, 1.0, 1.0, 0.42, 0.5, "A", "none"),
        ("sh7:2", "reservation", "ask", 1, 2.0, 2.0, 0.42, 0.5, "A", "none"),
        ("sh8:1", "reservation", "ask", 2, 1.0, 1.0, 0.43, 0.5, "A", "none"),
        ("sh8:2", "reservation", "ask", 2, 2.0, 2.0, 0.43, 0.5, "A", "none"),
        ("sh11:1", "fair", "ask", 1, 1.0, 1.0, 0.44, 0.9, "A", "kill:k3"),
        ("sh11:2", "fair", "ask", 1, 2.0, 2.0, 0.44, 0.9, "A", "kill:k3"),
    ]


def test_touch_on_leaves_the_other_anchors_fills_unchanged():
    on = [f[1:] for f in _fills(_run(touch=True)) if f[1] != TOUCH]
    off = [f[1:] for f in _fills(_run(touch=False))]
    assert on == off  # sids differ (touch takes numbers too); everything else matches


def test_touch_fill_records_have_the_same_shape_as_an_anchor_fill():
    sb = ShadowBook([1.0], offsets=(1,), latency_s=0.0)
    sb.step(0.0, "slug", 300.0, {"fair": 0.41}, TWO_SIDED, "none")
    sb.on_print("slug", 0.39, 5.0, False, 1.0)  # through the 0.40 bids
    by_anchor = {f["anchor"]: f for f in sb.fills}
    assert set(by_anchor) == {"fair", TOUCH}
    assert set(by_anchor["fair"]) == set(by_anchor[TOUCH])
    assert by_anchor[TOUCH]["offset"] == 0 and by_anchor[TOUCH]["price"] == pytest.approx(0.40)


def test_touch_fills_are_marked_and_reported_by_anchor_and_offset():
    sb = ShadowBook([1.0], offsets=(), latency_s=0.0)
    sb.step(0.0, "slug", 300.0, {}, TWO_SIDED, "none")
    sb.on_print("slug", 0.40, 60.0, False, 1.0)  # 50 ahead, 10 beyond: one contract at 0.40
    assert [(f["anchor"], f["offset"], f["side"]) for f in sb.fills] == [(TOUCH, 0, "bid")]
    sb.mark(3.0, _book([(0.41, 1.0)], [(0.43, 1.0)]))  # mid 0.42, two seconds on
    sb.settle("slug", up_won=False)
    table = kpi.markout_table(sb.fills, by=lambda f: f"{f['anchor']}|k{f['offset']}", boot=0)
    assert table["touch|k0"]["1"]["n_fills"] == 1
    assert table["touch|k0"]["1"]["value"] == pytest.approx(2.0)  # bought 0.40, mid 0.42
    assert table["touch|k0"]["settle"]["value"] == pytest.approx(-40.0)  # Up lost


def _run(*, touch: bool) -> ShadowBook:
    """A scripted two-anchor run with a moving book, a halt reason, a missing anchor, settle."""
    sb = ShadowBook([1.0, 2.0], offsets=(1, 2), latency_s=0.15, touch=touch)
    both = {"fair": 0.41, "reservation": 0.405}
    sb.step(0.0, "A", 300.0, both, _book([(0.40, 50.0), (0.39, 20.0)],
                                         [(0.42, 30.0), (0.43, 10.0)]), "none")
    sb.step(0.2, "A", 300.0, both, _book([(0.40, 50.0), (0.39, 20.0)],
                                         [(0.42, 30.0), (0.43, 10.0)]), "none")
    sb.on_print("A", 0.40, 30.0, False, 0.2)
    sb.step(0.3, "A", 300.0, both, _book([(0.40, 20.0), (0.39, 20.0)],
                                         [(0.42, 30.0), (0.43, 10.0)]), "none")
    sb.on_print("A", 0.39, 25.0, False, 0.3)
    sb.step(0.4, "A", 300.0, {"fair": 0.43, "reservation": 0.405},
            _book([(0.41, 40.0), (0.40, 5.0)], [(0.43, 20.0), (0.44, 9.0)]), "kill:k3")
    sb.on_print("A", 0.43, 40.0, True, 0.5)
    sb.step(0.7, "A", 300.0, {"fair": 0.43, "reservation": None},
            _book([(0.41, 40.0)], [(0.43, 20.0)]), "halt:blackout")
    sb.on_print("A", 0.44, 15.0, True, 0.9)
    sb.mark(3.0, _book([(0.41, 1.0)], [(0.43, 1.0)]))
    sb.step(1.0, "B", 300.0, {"fair": 0.5}, _book([(0.49, 5.0)], [(0.51, 5.0)]), "none")
    sb.step(1.1, "A", 300.0, {"fair": 0.43}, None, "none")
    sb.on_print("A", 0.40, 80.0, False, 1.2)
    sb.settle("A", up_won=True)
    return sb


def _fills(sb: ShadowBook) -> list[tuple]:
    return [
        (f["sid"], f["anchor"], f["side"], f["offset"], f["size"], round(f["qty"], 6),
         f["price"], f["t"], f["slug"], f["blocked"])
        for f in sb.fills
    ]
