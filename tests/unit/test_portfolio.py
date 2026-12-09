"""Portfolio view and historic ledger P&L (strategy/live/portfolio.py), and the snapshot's
`portfolio` key (LiveApp.snapshot)."""
import json
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from ledger.store import Ledger
from strategy.live.portfolio import (
    PnlCache,
    last_known_mid,
    ledger_pnl,
    mark_value,
    open_positions,
    portfolio,
    usable_mid,
)
from tests.unit.test_live_app import SLUG, T0, frame, make_app

NY = ZoneInfo("America/New_York")
DAY = datetime(2026, 12, 6, 15, 0, tzinfo=NY).timestamp()   # a New York date, 15:00 local


@pytest.fixture
def app_env(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    return clock, books, app


# ---- marks ----------------------------------------------------------------------------------

@pytest.mark.parametrize(("q", "mid", "value"), [
    (10.0, 0.6, 6.0),        # long Up: q * mid
    (-10.0, 0.6, 4.0),       # short Up (long Down): |q| * (1 - mid)
    (0.0, 0.6, 0.0),         # flat
    (10.0, 0.0, 0.0),        # long at mid 0 is worthless
    (-10.0, 0.0, 10.0),      # short at mid 0 pays 1 per contract
    (10.0, 1.0, 10.0),       # long at mid 1 pays 1 per contract
    (-10.0, 1.0, 0.0),       # short at mid 1 is worthless
])
def test_mark_value_long_short_flat_and_the_ends(q, mid, value):
    assert mark_value(q, mid) == pytest.approx(value)


def test_usable_mid_refuses_missing_non_finite_and_out_of_range_values():
    assert usable_mid(0.5) == 0.5 and usable_mid(0) == 0.0 and usable_mid(1) == 1.0
    for bad in (None, float("nan"), float("inf"), -0.01, 1.01, True, "0.5"):
        assert usable_mid(bad) is None, bad


def test_last_known_mid_skips_one_sided_frames_and_takes_the_newest_usable():
    assert last_known_mid([(1.0, 0.4), (2.0, 0.5), (3.0, None)]) == 0.5
    assert last_known_mid([(1.0, None)]) is None
    assert last_known_mid(()) is None


def test_open_positions_drop_flat_and_settled_rolled_windows():
    q = {"A": 6.0, "B": -5.0, "C": 0.0, "D": 3.0}
    rolled = {"A": None, "B": None}        # windows the app rolled past
    settle_due = {"B": 1.0}                # rolled but not yet settled: still open
    assert open_positions(q, rolled, settle_due) == {"B": -5.0, "D": 3.0}


# ---- portfolio() ----------------------------------------------------------------------------

def test_portfolio_marks_a_long_and_a_short_and_adds_cash():
    p = portfolio(100.0, {"A": 10, "B": -5}, {"A": 0.6, "B": 0.3})
    assert p["unrealized"] == pytest.approx(6.0 + 3.5)
    assert p["balance"] == pytest.approx(109.5)
    assert p["positions"]["B"] == {"q": -5.0, "mid": 0.3, "value": 3.5, "source": "book"}
    assert p["stale"] is False
    assert p["realized"] is None and p["total"] is None and p["fills"] is None


def test_portfolio_adds_ledger_realized_and_total_when_given():
    ledger = {"realized": 0.66, "fills": 3, "since": "2026-12-06"}
    p = portfolio(100.0, {"A": 10, "B": -5}, {"A": 0.6, "B": 0.3}, ledger=ledger)
    assert p["realized"] == 0.66
    assert p["total"] == pytest.approx(0.66 + 9.5)
    assert p["fills"] == 3 and p["since"] == "2026-12-06"


def test_missing_or_one_sided_book_uses_last_mid_or_zero_and_flags_stale():
    p = portfolio(50.0, {"A": 10, "B": -5, "C": 2},
                  {"A": None, "B": None, "C": 0.5}, {"A": 0.7})
    assert p["positions"]["A"] == {"q": 10.0, "mid": 0.7, "value": 7.0, "source": "last"}
    # no book and no last mid: valued at 0, never better than it is (mid 0 would value a
    # short at its full |q|)
    assert p["positions"]["B"] == {"q": -5.0, "mid": None, "value": 0.0, "source": "none"}
    assert p["positions"]["C"]["source"] == "book"
    assert p["unrealized"] == pytest.approx(7.0 + 0.0 + 1.0)
    assert p["stale"] is True


def test_a_non_finite_mid_counts_as_missing_so_the_json_stays_valid():
    p = portfolio(10.0, {"A": 4}, {"A": float("nan")})
    assert p["positions"]["A"]["source"] == "none" and p["stale"] is True
    json.dumps(p, allow_nan=False)


def test_cash_none_leaves_the_balance_unknown_but_still_marks_positions():
    p = portfolio(None, {"A": 10}, {"A": 0.5})
    assert p["cash"] is None and p["balance"] is None
    assert p["unrealized"] == pytest.approx(5.0)


def test_flat_positions_are_not_listed():
    p = portfolio(1.0, {"A": 0.0}, {"A": 0.5})
    assert p["positions"] == {} and p["unrealized"] == 0.0 and p["balance"] == 1.0


# ---- ledger_pnl() on a real ledger ----------------------------------------------------------

def record_history(led: Ledger) -> None:
    """Deposit 100; window A: buy 10 Up at 0.40 (maker), sell 4 at 0.55 (taker, fee 0.05, rebate
    0.01), settled Up with 6 long (payout 6); window B: 5 Up short at 0.30 (maker), still open."""
    led.record_cash(100, kind="deposit", ref="dep-1", local_ts=DAY)
    led.record_balance(100, local_ts=DAY + 1)
    led.record_fill("f1", order_id="o1", market_slug="A", intent="ORDER_INTENT_BUY_LONG",
                    side="bid", price=0.40, qty=10, liquidity="maker", local_ts=DAY + 2)
    led.record_fill("f2", order_id="o2", market_slug="A", intent="ORDER_INTENT_SELL_LONG",
                    side="ask", price=0.55, qty=4, liquidity="taker", venue_fee_usd=0.05,
                    rebate_usd=0.01, local_ts=DAY + 3)
    led.record_settlement("A", "up", local_ts=DAY + 4)
    led.record_fill("f3", order_id="o3", market_slug="B", intent="ORDER_INTENT_BUY_SHORT",
                    side="ask", price=0.30, qty=5, liquidity="maker", local_ts=DAY + 5)


def test_ledger_pnl_on_a_real_ledger_excludes_deposits_and_balances(tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    record_history(led)
    pnl = ledger_pnl(led.rows())
    # fills: -4.00 (buy), +2.20 - 0.05 + 0.01 (sell), -3.50 (short); settlement +6.00
    assert pnl["realized"] == pytest.approx(-4.0 + 2.16 - 3.5 + 6.0)      # 0.66
    assert pnl["capital"] == pytest.approx(100.0)
    assert pnl["fills"] == 3
    assert pnl["since"] == "2026-12-06"
    assert pnl["first_ts"] == pytest.approx(DAY)
    # the ledger's own cash is capital plus realized
    assert float(led.expected_cash()) == pytest.approx(pnl["capital"] + pnl["realized"])


def test_portfolio_total_is_balance_minus_deposits(tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    record_history(led)
    pnl = ledger_pnl(led.rows())
    open_q = led.positions()                         # window B only
    p = portfolio(float(led.expected_cash()), {s: float(v) for s, v in open_q.items()},
                  {"B": 0.30}, ledger=pnl)
    assert p["unrealized"] == pytest.approx(3.5)     # 5 short at mid 0.30
    assert p["total"] == pytest.approx(0.66 + 3.5)
    assert p["balance"] - pnl["capital"] == pytest.approx(p["total"])


def test_bust_correction_withdrawal_and_adjustment_are_counted_as_the_ledger_books_them(
        tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    record_history(led)
    led.record_bust("f2", "venue cancelled the sell", local_ts=DAY + 6)  # -2.16, and window A's
    # payout moves from 6 to 10 (a settlement correction of +4.00)
    led.record_cash(-20, kind="withdrawal", ref="wd-1", local_ts=DAY + 7)
    led.record_cash(0.25, kind="adjustment", ref="adj-1", local_ts=DAY + 8)
    pnl = ledger_pnl(led.rows())
    assert pnl["realized"] == pytest.approx(0.66 - 2.16 + 4.0 + 0.25)   # 2.75
    assert pnl["capital"] == pytest.approx(80.0)
    assert pnl["fills"] == 2                          # f2 is busted; f1 and f3 remain
    assert float(led.expected_cash()) == pytest.approx(pnl["capital"] + pnl["realized"])


def test_an_empty_ledger_has_no_since_and_no_pnl(tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    pnl = ledger_pnl(led.rows())
    assert pnl["realized"] == 0.0 and pnl["fills"] == 0
    assert pnl["since"] is None and pnl["first_ts"] is None


def test_since_is_the_first_row_date_in_new_york(tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    late = datetime(2026, 12, 7, 2, 30, tzinfo=ZoneInfo("UTC")).timestamp()  # Dec 6 evening NY
    led.record_balance(10, local_ts=late)
    assert ledger_pnl(led.rows())["since"] == "2026-12-06"


# ---- the memo -------------------------------------------------------------------------------

def test_pnl_cache_recomputes_only_when_the_key_changes():
    calls = []

    def compute():
        calls.append(1)
        return {"n": len(calls)}

    cache = PnlCache()
    assert cache.get(("f", 10), compute) == {"n": 1}
    assert cache.get(("f", 10), compute) == {"n": 1}
    assert cache.get(("f", 11), compute) == {"n": 2}
    assert cache.get(None, compute) == {"n": 3}      # no key: always recomputed
    assert cache.get(None, compute) == {"n": 4}
    assert cache.get(("f", 11), compute) == {"n": 2}  # the keyed slot was not replaced


# ---- LiveApp.snapshot()["portfolio"] --------------------------------------------------------

def test_snapshot_portfolio_without_a_ledger(app_env):
    clock, books, app = app_env
    frame(books, clock)                              # mid 0.745
    app.cash = 50.0
    app.q = {SLUG: 10.0, "OLD-WINDOW": 4.0}
    app._past_windows = {"OLD-WINDOW": None}         # rolled and settled: not marked again
    pf = app.snapshot()["portfolio"]
    assert {"cash", "unrealized", "balance", "positions", "stale", "realized", "total",
            "fills", "since"} <= pf.keys()
    assert pf["balance"] == pytest.approx(50.0 + 7.45)
    assert list(pf["positions"]) == [SLUG]
    assert pf["stale"] is False
    assert pf["realized"] is None and pf["total"] is None
    json.dumps(pf, allow_nan=False)


def test_snapshot_portfolio_adds_ledger_pnl_and_recomputes_only_on_new_rows(app_env, tmp_path):
    clock, books, app = app_env
    led = Ledger(tmp_path / "ledger")
    app.ledger = led
    led.record_cash(100, kind="deposit", ref="d-1", local_ts=clock[0])
    led.record_fill("f1", order_id="o1", market_slug=SLUG, intent="ORDER_INTENT_BUY_LONG",
                    side="bid", price=0.40, qty=10, liquidity="maker", local_ts=clock[0])
    app.cash = 96.0
    app.q = {SLUG: 10.0}
    frame(books, clock)                              # mid 0.745
    reads = []
    real_rows = led.rows

    def counted_rows():
        reads.append(1)
        return real_rows()

    led.rows = counted_rows                          # instance override: counts reads
    pf1 = app.snapshot()["portfolio"]
    pf2 = app.snapshot()["portfolio"]
    assert len(reads) == 1                           # the second poll reused the memo
    assert pf1["realized"] == pytest.approx(-4.0)
    assert pf1["unrealized"] == pytest.approx(7.45)
    assert pf1["total"] == pytest.approx(3.45)
    assert pf1["balance"] == pytest.approx(103.45)
    assert pf1["fills"] == 1 and pf2["total"] == pf1["total"]
    assert pf1["since"] == datetime.fromtimestamp(clock[0], NY).date().isoformat()
    led.record_cash(1.0, kind="adjustment", ref="adj-1", local_ts=clock[0])
    pf3 = app.snapshot()["portfolio"]
    assert len(reads) == 2                           # a new row changed the file size
    assert pf3["realized"] == pytest.approx(-3.0)


def test_a_failing_ledger_read_answers_an_error_and_keeps_the_snapshot(app_env, tmp_path):
    clock, books, app = app_env
    led = Ledger(tmp_path / "ledger")
    app.ledger = led

    def broken_rows():
        raise OSError("ledger unreadable")

    led.rows = broken_rows
    snap = app.snapshot()
    assert snap["portfolio"] == {"error": "OSError: ledger unreadable"}
    assert "kill_switches" in snap and "now" in snap


def test_total_is_anchored_on_the_venue_balance_and_shows_the_ledger_gap(tmp_path: Path):
    """2026-12-09: a flatten filled as maker was booked with a 0.04 taker fee; the ledger total
    then understated the venue's. The total follows the venue; ledger_gap shows the drift."""
    led = Ledger(tmp_path / "ledger")
    record_history(led)
    pnl = ledger_pnl(led.rows())
    assert pnl["first_balance"] == pytest.approx(100.0)
    assert pnl["capital_after_first_balance"] == pytest.approx(0.0)
    venue_cash = float(led.expected_cash()) + 0.04          # the venue charged 0.04 less
    p = portfolio(venue_cash, {"B": -5.0}, {"B": 0.30}, ledger=pnl)
    assert p["total"] == pytest.approx(0.66 + 3.5 + 0.04)
    assert p["ledger_gap"] == pytest.approx(0.04)
    assert p["ledger_realized"] == pytest.approx(0.66)
    assert p["realized"] == pytest.approx(p["total"] - p["unrealized"])


def test_deposits_after_the_first_balance_are_not_p_and_l(tmp_path: Path):
    led = Ledger(tmp_path / "ledger")
    led.record_balance(10, local_ts=DAY)
    led.record_cash(5, kind="deposit", ref="dep-2", local_ts=DAY + 1)
    p = portfolio(15.0, {}, {}, ledger=ledger_pnl(led.rows()))
    assert p["total"] == pytest.approx(0.0) and p["ledger_gap"] == pytest.approx(0.0)
