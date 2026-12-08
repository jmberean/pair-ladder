"""W5-1: an order resting at a window roll stays in app.orders forever (read-only demo).

Drives the real LiveApp against the unit-test FakeVenue (no network, no keys). A quote rests
in window 1; the clock jumps past its end (loop stall / failed cancel at the boundary); the roll
cancel-alls it (cancel_acked) but later reconciles only read orders of the CURRENT window, so
the order is never dropped, `_wind_down_wait` never returns None, and a fill on it would never
reach the books.
"""
import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import tests.unit.test_live_app as t  # noqa: E402


def main() -> None:
    tmp = Path(tempfile.mkdtemp())
    clock = [t.T0 + 100]
    time.time = lambda: clock[0]
    venue, books, app = t.make_app(tmp, clock)
    t.frame(books, clock)
    t.run(app, clock, 2)
    print("resting orders on venue:", [o["id"] for o in venue.orders])
    slug2 = "cpc-btc-updown-5m-2026-11-29-1018z"
    clock[0] = t.T0 + 350.0
    venue.market_doc = t.market(slug=slug2, start=t.T0 + 300, end=t.T0 + 600)
    t.frame(books, clock, slug=slug2)
    for i in range(8):
        clock[0] += 6.0                      # past reconcile_orders_s each time
        t.frame(books, clock, slug=slug2)
        t.run(app, clock)
    print("window now:", app.window.slug)
    print("venue open orders:", venue.orders)
    print("app.orders:", {k: (o.slug[-5:], o.cancel_acked is not None) for k, o in app.orders.items()})
    app.wind_down = True
    print("wind_down_wait:", app._wind_down_wait())


main()
