"""W5-2: a fill that is busted and then filled again to the same cumulative quantity is not
booked the second time (fill id = order id + cumulative qty is never released by a bust).
Read-only demo on the unit-test FakeVenue; no network, no keys."""
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import tests.unit.test_live_app as t  # noqa: E402
from strategy.live.app import Order  # noqa: E402


def main() -> None:
    clock = [t.T0 + 100]
    time.time = lambda: clock[0]
    venue, books, app = t.make_app(Path(tempfile.mkdtemp()), clock)
    t.frame(books, clock)
    t.run(app, clock, 1)
    now = clock[0]
    o = Order("X1", t.SLUG, "bid", 0.30, 1.0, 1.0, now, 0.30, intent="ORDER_INTENT_BUY_LONG")
    d1 = app._book_delta(o, 1.0, now); o.leaves = 0.0
    print("fill   cum=1 ->", d1, "booked ids", sorted(app._booked))
    d2 = app._book_delta(o, -1.0, now); o.leaves = 1.0       # venue takes it back (cum 0)
    print("bust   cum=0 ->", d2)
    d3 = app._book_delta(o, 1.0, now); o.leaves = 0.0        # venue fills it again (cum 1)
    print("refill cum=1 ->", d3, "(expected +1.0; 0.0 means the real refill is not booked)")


main()
