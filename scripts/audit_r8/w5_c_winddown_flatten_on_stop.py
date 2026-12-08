"""W5-3: WIND DOWN says "never a taker order", but a STOP / Ctrl-C / duration end DURING a
wind-down (not the wind-down's own completion) is an orderly stop, so `--flatten-on-stop`
sends a taker SELL_LONG at the bid. Read-only demo on the unit-test FakeVenue."""
import asyncio
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import pytest  # noqa: E402

import tests.unit.test_live_app as t  # noqa: E402


def main() -> None:
    mp = pytest.MonkeyPatch()
    clock, venue, books, app = t._long_one(Path(tempfile.mkdtemp()), mp)
    app.wind_down = True
    app.flatten_on_stop = True
    app.exit_reason = "stop requested (dashboard)"       # operator pressed STOP mid wind-down
    n = len(venue.created)
    asyncio.run(app._shutdown([], None))
    sent = venue.created[n:]
    print("taker orders sent during shutdown of a wind-down:",
          [(r["intent"], r["price"]["value"], r["participateDontInitiate"]) for r in sent])
    mp.undo()


main()
