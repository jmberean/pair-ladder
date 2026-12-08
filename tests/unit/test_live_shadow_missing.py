"""Shadow markouts record unavailable mids and report their coverage."""

from collections import Counter

import pytest

from scripts import pilot_report
from strategy.live.research import ShadowBook
from venues.pm_us.books import Book, VenueBooks

SLUG = "btc-5m-test"
TWO_SIDED = Book(((0.40, 2.0),), ((0.44, 2.0),), 0.0)
ONE_SIDED = Book(((0.40, 2.0),), (), 1.0)


def shadow_with_fill():
    shadow = ShadowBook([1.0], offsets=(), latency_s=0.0)
    shadow.step(0.0, SLUG, 300.0, {}, TWO_SIDED, "quoting")
    shadow.on_print(SLUG, 0.40, 3.0, False, 0.0)
    assert len(shadow.fills) == 1
    return shadow, shadow.fills[0]


@pytest.mark.parametrize("book", [ONE_SIDED, None])
def test_absent_fallback_mid_is_recorded_once_at_the_due_horizon(book):
    shadow, fill = shadow_with_fill()
    assert shadow.mark(0.9, book) == []
    assert shadow.mark(1.0, book) == [(fill, "1")]
    assert fill["marks"] == {"1": None}
    assert shadow.mark(2.0, TWO_SIDED) == []
    assert shadow.mark(5.0, TWO_SIDED) == [(fill, "5")]
    assert fill["marks"] == {"1": None, "5": 2.0}
    assert shadow.settle(SLUG, up_won=True) == [fill]
    assert fill["marks"]["settle"] == 60.0


def test_a_later_current_mid_does_not_fill_a_historical_gap():
    shadow, fill = shadow_with_fill()
    books = VenueBooks()
    books._record_mid(SLUG, 0.0, TWO_SIDED.mid)
    books._record_mid(SLUG, 1.0, ONE_SIDED.mid)
    books._record_mid(SLUG, 2.0, TWO_SIDED.mid)
    assert shadow.mark(2.0, TWO_SIDED, mid_at=books.mid_at) == [(fill, "1")]
    assert shadow.mark(5.0, TWO_SIDED, mid_at=books.mid_at) == [(fill, "5")]
    assert fill["marks"] == {"1": None, "5": 2.0}


def shadow_run(rows, *, stats=None):
    return {
        "run_id": "shadow-test",
        "environment": "paper",
        "root": "paper",
        "manifest": {},
        "summary": None if stats is None else {"stats": stats},
        "params": {},
        "ledger": [],
        "streams": {**dict.fromkeys(pilot_report.STREAMS, ()), "shadow": rows},
    }


def mark(sid, h, cents, **fields):
    return {"kind": "mark", "id": sid, "h": h, "cents": cents, **fields}


def test_report_counts_joined_missing_shadow_marks_by_id_and_horizon():
    _, fill = shadow_with_fill()
    sid = fill["sid"]
    run = shadow_run([
        fill,
        {**fill, "qty": 0.5, "t": 0.5},
        mark(sid, "1", None, reason="no_mid"),
        mark(sid, "1", None),
        mark(sid, "5", None, reason="no_mid"),
        mark(sid, "5", 2.0),
        mark(sid, "30", None),
        mark("orphan", "60", None),
        mark(sid, "settle", 60.0),
    ])
    counts = Counter()
    fills = pilot_report.shadow_of(run, counts)
    assert counts == {"1": 1, "30": 1}
    assert [row["marks"] for row in fills] == [{"5": 2.0, "settle": 60.0}] * 2
    report = pilot_report.build(run)
    assert report["shadow_marks_missing_no_mid"] == {"1": 1, "5": 0, "30": 1, "60": 0}
    curve = report["shadow_curve"][pilot_report.LADDER_SLOT]
    assert curve["1"]["n_fills"] == 0
    assert curve["5"]["value"] == 2.0
    assert "30 s shadow marks missing (no mid): 1" in pilot_report.render(report)


def test_report_does_not_infer_shadow_coverage_from_the_real_fill_counter():
    _, fill = shadow_with_fill()
    rows = [fill, mark(fill["sid"], "1", 2.0)]
    legacy = pilot_report.build(shadow_run(rows))
    real_fill_counter = pilot_report.build(shadow_run(rows, stats={"marks_no_mid": 0}))
    assert legacy["shadow_marks_missing_no_mid"] is None
    assert "1 s shadow marks missing (no mid): -" in pilot_report.render(legacy)
    assert real_fill_counter["shadow_marks_missing_no_mid"] is None
    assert "1 s shadow marks missing (no mid): -" in pilot_report.render(real_fill_counter)
