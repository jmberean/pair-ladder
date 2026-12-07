"""Audit B2 (the $10 budget survives restarts) and M1 (reducing orders past the position)."""

from __future__ import annotations

import json
import os
from datetime import date, timedelta

import pytest

from risk import anchor as anchor_mod
from risk.anchor import HISTORY_MAX, AnchorError, DayAnchor
from risk.guard import Caps, Guard, GuardError
from venues.pm_us.orders import reduce_excess_cost

SLUG = "cpc-btc-updown-5m-2026-12-01-0105z"
DAY = "2026-12-06"
NEXT = "2026-12-07"
BUY_LONG = "ORDER_INTENT_BUY_LONG"
SELL_LONG = "ORDER_INTENT_SELL_LONG"
SELL_SHORT = "ORDER_INTENT_SELL_SHORT"


# ---- helpers -----------------------------------------------------------------------------

def make_guard(tmp_path) -> Guard:
    caps = Caps(max_loss_usd=10.0, max_order_contracts=5.0, max_position_contracts=10.0,
                max_open_orders=4, allowed_slug_prefixes=("cpc-btc-updown-",),
                kill_file=tmp_path / "KILL")
    return Guard(caps, "yes")


def order(intent, px, qty=1, slug=SLUG):
    return {"marketSlug": slug, "intent": intent, "quantity": qty,
            "price": {"value": f"{px:.2f}", "currency": "USD"}}


def resting(intent, px, qty, slug=SLUG):
    return {"marketSlug": slug, "intent": intent, "price": {"value": f"{px:.2f}"},
            "leavesQuantity": str(qty)}


# ---- DayAnchor ---------------------------------------------------------------------------

def test_ensure_keeps_first_anchor_on_the_same_day(tmp_path):
    path = tmp_path / "anchor.json"
    a = DayAnchor(path)
    assert a.get(DAY) is None                                   # missing file: no anchor yet
    assert a.ensure(DAY, 35.0, now=1000.0, run_id="run1") == 35.0
    assert a.ensure(DAY, 25.5, now=2000.0, run_id="run2") == 35.0   # restart: first anchor
    assert DayAnchor(path).get(DAY) == 35.0                     # a new instance reads it too
    rec = json.loads(path.read_text())
    assert rec["day"] == DAY and rec["anchor_cash"] == 35.0
    assert rec["set_at"] == 1000.0 and rec["run_id"] == "run1" and rec["note"] == ""
    assert rec["history"] == []


def test_ensure_on_a_new_day_writes_a_new_anchor_and_keeps_history(tmp_path):
    a = DayAnchor(tmp_path / "anchor.json")
    a.ensure(DAY, 35.0, now=1000.0)
    assert a.ensure(NEXT, 25.5, now=90000.0, run_id="run3") == 25.5
    assert a.get(NEXT) == 25.5
    assert a.get(DAY) is None                                   # only the current day is held
    rec = json.loads((tmp_path / "anchor.json").read_text())
    assert rec["history"] == [{"day": DAY, "anchor_cash": 35.0, "set_at": 1000.0,
                               "run_id": "", "note": ""}]


def test_reset_needs_a_note(tmp_path):
    a = DayAnchor(tmp_path / "anchor.json")
    a.ensure(DAY, 35.0, now=1.0)
    for note in ("", "   "):
        with pytest.raises(ValueError):
            a.reset(DAY, 40.0, now=2.0, note=note)
    assert a.get(DAY) == 35.0                                   # nothing changed


def test_reset_replaces_the_anchor_and_keeps_history(tmp_path):
    path = tmp_path / "anchor.json"
    a = DayAnchor(path)
    a.ensure(DAY, 35.0, now=1.0, run_id="run1")
    assert a.reset(DAY, 40.0, now=2.0, note=" deposit $5 ", run_id="op") == 40.0
    assert a.get(DAY) == 40.0
    rec = json.loads(path.read_text())
    assert rec["note"] == "deposit $5" and rec["run_id"] == "op"
    assert [h["anchor_cash"] for h in rec["history"]] == [35.0]


def test_history_is_capped(tmp_path):
    a = DayAnchor(tmp_path / "anchor.json")
    days = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(65)]
    for i, day in enumerate(days):
        a.ensure(day, 10.0 + i, now=float(i))
    rec = json.loads((tmp_path / "anchor.json").read_text())
    assert len(rec["history"]) == HISTORY_MAX == 60
    assert rec["history"][-1]["day"] == days[-2] and rec["history"][0]["day"] == days[4]
    assert rec["day"] == days[-1]


@pytest.mark.parametrize("content", [
    b"",
    b"{not json",
    b"\xff\xfe\x00",
    b"[]",
    b'{"day": "2026-12-06", "anchor_cash": NaN, "history": []}',
    b'{"day": "2026-12-06", "anchor_cash": -1, "history": []}',
    b'{"day": "2026-12-06", "anchor_cash": "35", "history": []}',
    b'{"day": "2026-12-06", "anchor_cash": true, "history": []}',
    b'{"day": "", "anchor_cash": 35}',
    b'{"anchor_cash": 35}',
    b'{"day": "2026-12-06", "anchor_cash": 35, "history": {}}',
    b'{"day": "2026-12-06", "anchor_cash": 35, "history": [{"day": 1}]}',
])
def test_corrupt_file_fails_closed_and_is_not_overwritten(tmp_path, content):
    path = tmp_path / "anchor.json"
    path.write_bytes(content)
    a = DayAnchor(path)
    with pytest.raises(AnchorError):
        a.get(DAY)
    with pytest.raises(AnchorError):
        a.ensure(DAY, 10.0, now=1.0)
    with pytest.raises(AnchorError):
        a.reset(DAY, 10.0, now=1.0, note="x")
    assert path.read_bytes() == content


def test_bad_inputs_are_refused_and_write_nothing(tmp_path):
    path = tmp_path / "sub" / "anchor.json"
    a = DayAnchor(path)
    for bad in (float("nan"), -1.0, float("inf"), True):
        with pytest.raises(ValueError):
            a.ensure(DAY, bad, now=1.0)
    with pytest.raises(ValueError):
        a.ensure("", 10.0, now=1.0)
    with pytest.raises(ValueError):
        a.ensure(DAY, 10.0, now=float("nan"))
    assert not path.exists()


def test_atomic_write_leaves_no_temp_files(tmp_path):
    a = DayAnchor(tmp_path / "state" / "anchor.json")
    a.ensure(DAY, 35.0, now=1.0)
    a.reset(DAY, 40.0, now=2.0, note="deposit")
    a.ensure(NEXT, 40.0, now=3.0)
    assert os.listdir(tmp_path / "state") == ["anchor.json"]


def test_failed_replace_keeps_the_old_file_and_no_temp(tmp_path, monkeypatch):
    path = tmp_path / "anchor.json"
    a = DayAnchor(path)
    a.ensure(DAY, 35.0, now=1.0)
    before = path.read_bytes()

    def boom(src, dst):
        raise OSError("disk went away")

    monkeypatch.setattr(anchor_mod.os, "replace", boom)
    with pytest.raises(AnchorError):
        a.reset(DAY, 40.0, now=2.0, note="deposit")
    assert path.read_bytes() == before
    assert os.listdir(tmp_path) == ["anchor.json"]


# ---- Guard: the anchor across two runs ---------------------------------------------------

def test_two_run_drill_budget_survives_a_restart(tmp_path):
    path = tmp_path / "anchor.json"
    # Run 1 starts at 35.0, loses 9.50 and ends (an OrderStateUnknown, say).
    g1 = make_guard(tmp_path)
    g1.set_anchor(DayAnchor(path).ensure(DAY, 35.0, now=1.0, run_id="run1"))
    g1.sync(35.0, [], {})
    g1.sync(25.5, [], {})
    assert g1.loss_used() == pytest.approx(9.5)

    # Run 2 is a new process. Its first balance read is 25.5, but the anchor is still 35.0.
    g2 = make_guard(tmp_path)
    g2.set_anchor(DayAnchor(path).ensure(DAY, 25.5, now=2.0, run_id="run2"))
    g2.sync(25.5, [], {})
    assert g2.start_cash == 35.0
    with pytest.raises(GuardError, match="loss budget"):      # 9.5 + 0.74 > 10
        g2.check(order(BUY_LONG, 0.74))
    assert g2.pending == []


def test_without_an_anchor_the_restart_gets_a_fresh_budget(tmp_path):
    # The old behaviour (audit B2): the lower balance becomes the new start.
    g = make_guard(tmp_path)
    g.sync(25.5, [], {})
    g.check(order(BUY_LONG, 0.74))
    assert g.loss_used() == pytest.approx(0.74)


def test_set_anchor_after_the_first_sync_replaces_the_start(tmp_path):
    g = make_guard(tmp_path)
    g.sync(25.5, [], {})
    g.set_anchor(35.0)
    assert g.start_cash == 35.0 and g.anchor_cash == 35.0
    g.sync(25.5, [], {})
    assert g.start_cash == 35.0
    assert g.loss_used() == pytest.approx(9.5)


def test_sync_without_anchor_uses_the_first_cash(tmp_path):
    g = make_guard(tmp_path)
    g.sync(30.0, [], {})
    g.sync(25.0, [], {})
    assert g.start_cash == 30.0 and g.anchor_cash is None


@pytest.mark.parametrize("bad", [float("nan"), -1.0, True])
def test_set_anchor_rejects_bad_cash(tmp_path, bad):
    with pytest.raises(ValueError):
        make_guard(tmp_path).set_anchor(bad)


# ---- M1: reducing orders past the position -----------------------------------------------

def test_reduce_excess_cost_values():
    assert reduce_excess_cost(SELL_LONG, 0.74, 3, 1, "yes") == pytest.approx(0.52)
    assert reduce_excess_cost(SELL_LONG, 0.74, 1, 1, "yes") == 0.0
    assert reduce_excess_cost(SELL_LONG, 0.74, 3, 5, "yes") == 0.0
    # SELL_SHORT past the short opens a long at the Up price: venue 0.30 on "no" is Up 0.70.
    assert reduce_excess_cost(SELL_SHORT, 0.30, 3, 1, "no") == pytest.approx(2 * 0.70)
    assert reduce_excess_cost(SELL_SHORT, 0.30, 2, 0, "yes") == pytest.approx(0.60)
    # Unverified convention: the worse of the two readings, as worst_case_cost charges.
    assert reduce_excess_cost(SELL_SHORT, 0.30, 2, 0, "unverified") == pytest.approx(2 * 0.70)
    assert reduce_excess_cost(BUY_LONG, 0.74, 3, 1, "yes") == 0.0


def test_sell_long_beyond_the_position_is_charged(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [], {SLUG: 1})
    g.check(order(SELL_LONG, 0.74, 3))
    assert g.pending[-1] == pytest.approx(0.52)
    assert g.loss_used() == pytest.approx(0.52)


def test_sell_long_within_the_position_is_free(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [], {SLUG: 1})
    g.check(order(SELL_LONG, 0.74, 1))
    assert g.pending[-1] == 0.0


def test_sell_short_beyond_the_position_is_charged(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [], {SLUG: -1})                 # short 1 Up, i.e. long 1 Down
    g.check(order(SELL_SHORT, 0.30, 2))           # venue price 0.30 on "yes": Up 0.30
    assert g.pending[-1] == pytest.approx(0.30)   # one contract past the short at p_up 0.30


def test_resting_sell_long_beyond_the_position_raises_resting_cost(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [resting(SELL_LONG, 0.74, 3)], {SLUG: 1})
    assert g.resting_cost == pytest.approx(0.52)
    g.sync(100.0, [resting(SELL_LONG, 0.74, 1)], {SLUG: 1})
    assert g.resting_cost == 0.0


def test_resting_reduce_without_a_slug_is_charged_as_opening(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [{"intent": SELL_LONG, "price": {"value": "0.74"}, "leavesQuantity": "2"}],
           {SLUG: 5})
    assert g.resting_cost == pytest.approx(2 * 0.26)


def test_reduce_charges_count_every_resting_and_pending_order(tmp_path):
    # Held long 1. Resting SELL_LONG 1 at 0.50, then two checks at 0.74 and 0.60. If all three
    # fill, two contracts open shorts; the worst is the two costliest: 0.50 + 0.40 = 0.90.
    g = make_guard(tmp_path)
    g.sync(100.0, [resting(SELL_LONG, 0.50, 1)], {SLUG: 1})
    g.check(order(SELL_LONG, 0.74, 1))
    g.check(order(SELL_LONG, 0.60, 1))
    assert g.resting_cost + sum(g.pending) == pytest.approx(0.90)


def test_release_removes_the_reduce_charge_and_reprices_the_rest(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [resting(SELL_LONG, 0.50, 1)], {SLUG: 1})
    first = {"marketSlug": SLUG, "intent": SELL_LONG, "quantity": 1,
             "price": {"value": "0.74"}}
    second = {"marketSlug": SLUG, "intent": SELL_LONG, "quantity": 1,
              "price": {"value": "0.60"}}
    g.check(first)
    g.check(second)
    assert g.resting_cost + sum(g.pending) == pytest.approx(0.90)
    g.release(first)                              # the venue refused it outright
    # Left: resting 0.50 and pending 0.60. Two contracts, one held: the worst is 0.50.
    assert g.resting_cost + sum(g.pending) == pytest.approx(0.50)
    assert len(g.pending) == 1


def test_release_of_an_unknown_order_is_a_no_op(tmp_path):
    g = make_guard(tmp_path)
    g.sync(100.0, [], {SLUG: 1})
    g.check(order(SELL_LONG, 0.74, 3))
    g.release(order(SELL_LONG, 0.50, 3))         # never checked
    assert len(g.pending) == 1 and g.pending[0] == pytest.approx(0.52)
