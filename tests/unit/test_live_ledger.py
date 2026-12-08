"""LiveApp wired to the ledger (plan 7.8): fills booked once under replay, maker and taker
liquidity, ghost fills, settlement rows, the balance cross-check, and a failed ledger write that
halts quoting until reset_ledger_halt(). Without a ledger nothing changes."""

import asyncio
import time
from decimal import Decimal
from pathlib import Path

import pytest

from ledger.store import Ledger, LedgerConflict
from risk.guard import Caps, Guard
from strategy.live.app import K_LEDGER, LiveApp, _qty_key
from strategy.live.params import LiveParams
from strategy.live.quoter import Want
from strategy.mvp_maker import EventLog
from tests.unit.test_live_app import (
    SLUG,
    T0,
    FakeFeed,
    FakeStream,
    FakeVenue,
    frame,
    make_app,
    market,
    run,
)
from venues.pm_us.books import VenueBooks


@pytest.fixture
def ledger_env(tmp_path: Path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    caps = Caps(10.0, 5.0, 10.0, 4, ("cpc-btc-updown-",), tmp_path / "KILL")
    guard = Guard(caps, "unverified")
    venue = FakeVenue(guard, clock)
    books = VenueBooks()
    ledger = Ledger(tmp_path / "ledger")
    app = LiveApp(venue, guard, LiveParams(size=3.0, require_gtd=False), "unverified",
                  EventLog(tmp_path / "ev"), FakeFeed(clock), books, FakeStream(),
                  clock_probe=lambda: (0.0, 0.1), ledger=ledger)
    asyncio.run(app.clock_check(clock[0]))

    async def sleep(dt):
        clock[0] += dt
    app._sleep = sleep
    app.gtd_checked = app.conv_checked = True
    return clock, venue, books, app, ledger


@pytest.mark.parametrize(("qty", "key"), [(3.0, "3"), (0.5, "0.5"), (100.0, "100"),
                                          (2.0000000001, "2"), (-0.0, "0"), (0.1 + 0.2, "0.3")])
def test_ledger_ids_format_quantities_deterministically(qty, key):
    assert _qty_key(qty) == key


def rows(ledger: Ledger, kind: str) -> list[dict]:
    return [r for r in ledger.rows() if r["type"] == kind]


def kinds(app: LiveApp) -> list[str]:
    return [e["kind"] for e in app.recent]


def quote_and_fill(clock, venue, books, app):
    """Quote, then the venue fills the whole order and we reconcile it. Reconciling alone, not
    a full tick, so no exit decision follows the fill. Returns the order id and its size."""
    frame(books, clock)
    run(app, clock)
    o = venue.orders[0]
    oid, qty = o["id"], float(o["quantity"])
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    asyncio.run(app._reconcile(app.window, clock[0], force_positions=True))
    return oid, qty


def test_a_fill_is_recorded_once_however_often_it_is_reconciled(ledger_env):
    clock, venue, books, app, ledger = ledger_env
    frame(books, clock)
    run(app, clock)
    o = venue.orders[0]
    oid, qty = o["id"], float(o["quantity"])          # 3 contracts
    # one contract fills: the venue lists the order with 2 left
    o["leavesQuantity"] = qty - 1
    venue.docs[oid].update(cumQuantity="1")
    venue.pos += 1
    clock[0] += app.p.reconcile_orders_s + 0.1
    for _ in range(3):
        asyncio.run(app._reconcile(app.window, clock[0], force_positions=True))
    assert [r["venue_fill_id"] for r in rows(ledger, "fill")] == [f"{oid}:1"]
    # the rest fills and leaves the book: the id carries the cumulative quantity
    venue.orders.remove(o)
    venue.docs[oid].update(state="ORDER_STATE_FILLED", cumQuantity=str(int(qty)))
    venue.pos += qty - 1
    for _ in range(2):
        asyncio.run(app._reconcile(app.window, clock[0], force_positions=True))
    assert [r["venue_fill_id"] for r in rows(ledger, "fill")] == [f"{oid}:1", f"{oid}:3"]
    assert ledger.position(SLUG) == qty
    assert app.stats["fills"] == 2 and app.stats["mismatches"] == 0


def test_maker_fills_are_post_only_and_exits_pay_the_taker_fee(ledger_env):
    clock, venue, books, app, ledger = ledger_env
    _, qty = quote_and_fill(clock, venue, books, app)
    maker = rows(ledger, "fill")[0]
    assert maker["liquidity"] == "maker" and maker["intent"] == "ORDER_INTENT_BUY_LONG"
    assert (maker["fee_usd"], maker["rebate_usd"], maker["fee_theta"]) == ("0", "0", "0.11")
    # the exit sells the position at 0.60 into the bid: a taker fill at once
    asyncio.run(app._place(app.window, Want("ask", 0.60, qty), 0.60, exit=True))
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    taker = rows(ledger, "fill")[-1]
    assert taker["liquidity"] == "taker" and taker["side"] == "ask"
    assert taker["intent"] == "ORDER_INTENT_SELL_LONG"
    # fee at the window's coefficient (0.11, as charged on Dec 7): 0.11 x 3 x 0.60 x 0.40 =
    # 0.0792, rounded per order to 0.08; rebate 70% of it (this test's LiveParams default)
    assert (taker["fee_theta"], taker["fee_expected_usd"], taker["fee_usd"]) == \
        ("0.11", "0.08", "0.08")
    assert taker["rebate_usd"] == "0.056"
    assert taker["cash_usd"] == "1.776"               # 1.80 proceeds - 0.08 fee + 0.056 rebate
    assert ledger.position(SLUG) == 0


def test_a_ghost_fill_is_booked_under_its_own_id_and_flagged(ledger_env):
    clock, venue, books, app, ledger = ledger_env
    frame(books, clock)
    run(app, clock)
    assert app.last_px.get("bid") is not None
    venue.pos = 2.0                                   # a fill this run never saw
    clock[0] += app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    assert app.switches.active("k9_reconciliation")
    (ghost,) = rows(ledger, "fill")
    assert ghost["venue_fill_id"] == f"ghost:{SLUG}:{int(clock[0] * 1_000_000_000)}"
    assert (ghost["qty"], ghost["side"], ghost["liquidity"]) == ("2", "bid", "maker")
    assert ghost["state"]["ghost"] is True and ghost["state"]["liquidity_assumed"] == "maker"
    assert ledger.position(SLUG) == 2


def test_settlement_is_recorded_with_the_venue_position_and_the_cash_cross_check_settles(
        ledger_env):
    clock, venue, books, app, ledger = ledger_env
    _, qty = quote_and_fill(clock, venue, books, app)
    venue.market_doc = market(resolved_up=True)
    clock[0] = T0 + 330
    app.settle_due[SLUG] = clock[0]
    asyncio.run(app._settlements(clock[0]))
    (s,) = rows(ledger, "settlement")
    assert (s["outcome"], s["payout_usd"]) == ("up", "3")
    assert Decimal(s["venue_position"]) == 3
    assert s["position_mismatch"] is False and s["window_end"] is not None
    # the venue credits the payout about a minute after close: pending until the lag passes
    asyncio.run(app._reconcile(app.window, clock[0] + 1, force_positions=True))
    assert app.snapshot()["ledger_cash_status"] == "pending"
    assert app.snapshot()["ledger_cash_diff"] is None
    venue.cash += qty
    clock[0] += app.p.balance_lag_s + 1
    asyncio.run(app._reconcile(app.window, clock[0], force_positions=True))
    snap = app.snapshot()
    assert snap["ledger_cash_status"] == "ok"
    assert snap["ledger_cash_diff"] == pytest.approx(0.0, abs=1e-6)
    assert not app.switches.active("k11_balance")


@pytest.mark.parametrize("error", [OSError("disk full"),
                                   LedgerConflict("fill recorded with other terms")])
def test_a_failed_ledger_write_halts_quoting_until_the_halt_is_reset(ledger_env, monkeypatch,
                                                                     error):
    clock, venue, books, app, ledger = ledger_env
    frame(books, clock)
    run(app, clock)
    oid = venue.orders[0]["id"]
    quotes = len(venue.created)
    real = ledger.record_fill

    def broken(*args, **kw):
        raise error
    monkeypatch.setattr(ledger, "record_fill", broken)
    venue.fill(oid)
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.switches.active(K_LEDGER) and "ledger_error" in kinds(app)
    assert "ledger_write" in app.snapshot()["halt"]
    assert len(venue.created) == quotes and venue.orders == []      # cancelled, not requoted
    clock[0] += 5.1
    frame(books, clock)
    run(app, clock)
    assert len(venue.created) == quotes                              # still halted
    with pytest.raises(ValueError, match="still fails"):
        app.reset_ledger_halt(approved_by="test")
    assert app.switches.active(K_LEDGER)
    monkeypatch.setattr(ledger, "record_fill", real)
    app.reset_ledger_halt(approved_by="test", note="disk back")
    assert not app.switches.active(K_LEDGER)
    # the queued fill went in on the retry, once
    assert [r["venue_fill_id"] for r in rows(ledger, "fill")] == [f"{oid}:3"]
    assert ledger.position(SLUG) == 3
    clock[0] += 5.1
    frame(books, clock)
    run(app, clock)
    assert len(venue.created) > quotes                               # quoting resumes


def test_a_ledger_cash_mismatch_is_an_event_and_does_not_halt(ledger_env):
    clock, venue, books, app, ledger = ledger_env
    app.feed.level = app.k[SLUG] * (1 + 7e-4) if SLUG in app.k else 90000.0 * (1 + 7e-4)
    frame(books, clock)
    run(app, clock)                                   # anchors the cross-check
    assert app.snapshot()["ledger_cash_status"] == "anchored"
    ledger.record_cash(1.0, kind="adjustment", ref="test-adjustment")  # $1 the venue lacks
    clock[0] += app.p.reconcile_positions_s + 1.0
    frame(books, clock)
    run(app, clock)
    snap = app.snapshot()
    assert snap["ledger_cash_status"] == "mismatch"
    assert snap["ledger_cash_diff"] == pytest.approx(-1.0)
    assert "ledger_balance" in kinds(app)
    assert not app.switches.active(K_LEDGER) and not app.switches.active("k11_balance")
    assert venue.orders                               # still quoting


def test_without_a_ledger_nothing_changes_and_the_snapshot_says_so(tmp_path, monkeypatch):
    clock = [T0 + 100]
    monkeypatch.setattr(time, "time", lambda: clock[0])
    venue, books, app = make_app(tmp_path, clock)
    frame(books, clock)
    run(app, clock)
    venue.fill(venue.orders[0]["id"])
    clock[0] += app.p.reconcile_orders_s + 0.1
    frame(books, clock)
    run(app, clock)
    assert app.ledger is None and app.stats["fills"] == 1 and not app._ledger_q
    snap = app.snapshot()
    assert snap["ledger_cash_diff"] is None and snap["ledger_cash_status"] is None
    assert K_LEDGER not in {k["name"] for k in snap["kill_switches"]}
    assert not any(k.startswith("ledger") for k in kinds(app))
