"""Append-only ledger: idempotency, fees, expected cash, reconciliation, corrections, CSV day
boundary, crash safety (plan 7.8)."""

from __future__ import annotations

import csv
import os
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from ledger import export
from ledger.store import Ledger, LedgerConflict, LedgerCorrupt, UnknownFill

ET = ZoneInfo("America/New_York")
SLUG = "cpc-btc-updown-5m-test"
OTHER = "cpc-btc-updown-5m-other"
NOON = datetime(2026, 12, 5, 12, 0, tzinfo=ET).timestamp()
BUY = "ORDER_INTENT_BUY_LONG"
SELL = "ORDER_INTENT_SELL_LONG"
SHORT_BUY = "ORDER_INTENT_BUY_SHORT"
SHORT_SELL = "ORDER_INTENT_SELL_SHORT"


def fill(led: Ledger, fid: str = "f1", **kw) -> bool:
    args = {"order_id": "o1", "market_slug": SLUG, "intent": BUY, "side": "bid",
            "price": "0.40", "qty": "5", "liquidity": "maker", "local_ts": NOON}
    args.update(kw)
    return led.record_fill(fid, **args)


def rows_of(led: Ledger, kind: str) -> list[dict]:
    return [r for r in led.rows() if r["type"] == kind]


def test_same_fill_id_is_ignored_including_after_restart(tmp_path):
    led = Ledger(tmp_path)
    assert fill(led) is True
    assert fill(led) is False
    assert len(led.rows()) == 1
    assert led.position(SLUG) == 5
    again = Ledger(tmp_path)
    assert fill(again) is False
    assert len(again.rows()) == 1
    assert again.position(SLUG) == 5


def test_conflicting_replay_raises(tmp_path):
    led = Ledger(tmp_path)
    fill(led)
    with pytest.raises(LedgerConflict):
        fill(led, qty="6")
    assert len(led.rows()) == 1


def test_busted_fill_is_not_resurrected_by_replay(tmp_path):
    led = Ledger(tmp_path)
    fill(led)
    led.record_bust("f1", "venue bust")
    assert fill(led) is False
    assert led.position(SLUG) == 0
    assert led.expected_cash() == 0


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"intent": "ORDER_INTENT_SELL_LONG", "side": "bid"}, "does not match intent"),
        ({"intent": "NOT_AN_INTENT"}, "not a US order intent"),
        ({"liquidity": "both"}, "maker' or 'taker"),
        ({"price": "1"}, "strictly between 0 and 1"),
        ({"price": "0"}, "strictly between 0 and 1"),
        ({"qty": "0"}, "must be positive"),
        ({"rebate_usd": "-0.01"}, "must not be negative"),
        ({"venue_fee_usd": "-0.01"}, "must not be negative"),
        ({"market_slug": ""}, "non-empty"),
        ({"liquidity": "taker"}, "needs fee_theta or venue_fee_usd"),
    ],
)
def test_invalid_fills_are_refused(tmp_path, kw, message):
    led = Ledger(tmp_path)
    with pytest.raises(ValueError, match=message):
        fill(led, **kw)
    assert led.rows() == []


@pytest.mark.parametrize(
    ("theta", "qty", "expected_fee"),
    [
        ("0.1", "1", "0.02"),       # 0.025 is a tie: half-even gives 0.02, half-up 0.03
        ("0.18", "1", "0.04"),      # 0.045 is a tie: half-even gives 0.04, half-up 0.05
        ("0.1", "2", "0.05"),       # exact, no rounding
        ("0.0695", "10", "0.17"),   # 0.17375 rounds to 0.17
    ],
)
def test_taker_fee_is_banker_rounded_to_the_cent(tmp_path, theta, qty, expected_fee):
    led = Ledger(tmp_path)
    fill(led, fee_theta=theta, qty=qty, price="0.50", liquidity="taker")
    assert led.rows()[0]["fee_usd"] == expected_fee


def test_fee_rounds_per_order_not_per_fill(tmp_path):
    led = Ledger(tmp_path)
    fill(led, "a", fee_theta="0.1", qty="1", price="0.50", liquidity="taker")
    fill(led, "b", fee_theta="0.1", qty="1", price="0.50", liquidity="taker")
    fees = [r["fee_usd"] for r in rows_of(led, "fill")]
    # Per fill, each 0.025 rounds to 0.02 and the order would pay 0.04. Per order the venue
    # rounds 0.05 once: the fills take 0.02 and then 0.03.
    assert fees == ["0.02", "0.03"]
    assert sum(Decimal(x) for x in fees) == Decimal("0.05")


def test_maker_pays_no_fee_and_a_venue_fee_is_checked(tmp_path):
    led = Ledger(tmp_path)
    fill(led, "m1")
    m = led.rows()[0]
    assert (m["fee_usd"], m["fee_expected_usd"], m["fee_mismatch"]) == ("0", "0", None)
    fill(led, "m2", order_id="o2", venue_fee_usd="0.02")
    m2 = led.rows()[1]
    assert m2["fee_source"] == "venue" and m2["fee_mismatch"] is True
    assert m2["cash_usd"] == "-2.02"


def test_taker_venue_fee_matching_expected_is_not_a_mismatch(tmp_path):
    led = Ledger(tmp_path)
    fill(led, "t1", liquidity="taker", fee_theta="0.1", qty="1", price="0.50",
         venue_fee_usd="0.02", rebate_usd="0.01")
    t = led.rows()[0]
    assert (t["fee_expected_usd"], t["fee_usd"], t["fee_source"]) == ("0.02", "0.02", "venue")
    assert t["fee_mismatch"] is False
    assert led.expected_cash() == Decimal("-0.51")  # buy 1 at 0.50, fee 0.02, rebate 0.01


def test_expected_cash_after_fills_fees_and_settlement(tmp_path):
    led = Ledger(tmp_path)
    assert led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "a", price="0.40", qty="5")                          # buy 5 Up: -2.00
    fill(led, "b", order_id="o2", intent=SELL, side="ask", price="0.60", qty="2",
         liquidity="taker", fee_theta="0.0695")                    # sell 2 Up: +1.20 - 0.03
    assert led.position(SLUG) == 3
    assert led.expected_cash() == Decimal("19.17")
    assert led.record_settlement(SLUG, "up", venue_position=3, local_ts=NOON)
    assert led.expected_cash() == Decimal("22.17")                 # + 3 paid on 3 Up
    assert led.position(SLUG) == 0 and led.positions() == {}
    assert Decimal(rows_of(led, "settlement")[0]["payout_usd"]) == 3
    assert rows_of(led, "settlement")[0]["position_mismatch"] is False
    assert Ledger(tmp_path).expected_cash() == Decimal("22.17")


def test_short_position_pays_when_down_wins(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("22.17", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "s1", market_slug=OTHER, intent=SHORT_BUY, side="ask", price="0.30",
         qty="4", liquidity="maker", order_id="o9")                # buy 4 Down at 0.70: -2.80
    assert led.position(OTHER) == -4
    assert led.expected_cash() == Decimal("19.37")
    led.record_settlement(OTHER, "down", venue_position=-4, local_ts=NOON)
    assert led.expected_cash() == Decimal("23.37")                 # + 4 paid on 4 Down


def test_settlement_with_venue_mismatch_is_flagged_and_conflicts_raise(tmp_path):
    led = Ledger(tmp_path)
    fill(led)
    assert led.record_settlement(SLUG, "up", venue_position=4, local_ts=NOON)
    assert rows_of(led, "settlement")[0]["position_mismatch"] is True
    assert led.record_settlement(SLUG, "up") is False
    with pytest.raises(LedgerConflict):
        led.record_settlement(SLUG, "down")
    with pytest.raises(ValueError, match="expected 'up' or 'down'"):
        led.record_settlement(OTHER, "yes")


def test_reconcile_balance_pass_and_fail(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led)                                                     # expected: 18.00
    assert led.reconcile_balance("18.00") == (True, Decimal("0"))
    assert led.reconcile_balance("18.005") == (True, Decimal("0.005"))
    ok, diff = led.reconcile_balance("17.98")
    assert ok is False and diff == Decimal("-0.02")
    ok, diff = led.reconcile_balance("18.02", tol=0.05)
    assert ok is True and diff == Decimal("0.02")


def test_bust_reverses_the_fill_and_the_settled_payout(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "a")                                                # -2.00
    led.record_settlement(SLUG, "up", venue_position=5, local_ts=NOON)   # +5.00
    assert led.expected_cash() == Decimal("23")
    assert led.record_bust("a", "venue cancelled the fill", local_ts=NOON) is True
    assert led.record_bust("a", "again") is False                  # busting twice is a no-op
    assert led.expected_cash() == Decimal("20")                   # fill and payout reversed
    bust = rows_of(led, "bust")[0]
    assert bust["qty"] == "-5"
    assert Decimal(bust["cash_usd"]) == 2 and Decimal(bust["trade_cash_usd"]) == 2
    corr = rows_of(led, "settlement_correction")[0]
    assert corr["cash_usd"] == "-5" and corr["position"] == "0"
    assert led.position(SLUG) == 0
    with pytest.raises(UnknownFill):
        led.record_bust("zzz", "never recorded")


def test_correction_busts_the_fill_and_books_its_replacement(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "a")
    led.record_settlement(SLUG, "up", venue_position=5, local_ts=NOON)
    replacement = {"order_id": "o1", "market_slug": SLUG, "intent": BUY, "side": "bid",
                   "price": "0.40", "qty": "4", "liquidity": "maker", "local_ts": NOON}
    assert led.record_correction("a", "venue adjusted the quantity", replacement_id="a2",
                                 **replacement) is True
    assert led.record_correction("a", "venue adjusted the quantity", replacement_id="a2",
                                 **replacement) is False       # a repeat writes nothing
    fills = rows_of(led, "fill")
    assert fills[1]["venue_fill_id"] == "a2" and fills[1]["corrects"] == "a"
    assert led.position(SLUG) == 0
    # deposit 20, fill -2.00, payout 5.00, bust +2.00, payout correction -1.00 (4 not 5),
    # replacement -1.60: 20 - 2 + 5 + 2 - 1 - 1.6 = 22.40
    assert led.expected_cash() == Decimal("22.40")
    assert Ledger(tmp_path).expected_cash() == Decimal("22.40")


def test_fill_recorded_after_settlement_moves_the_payout(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    led.record_settlement(SLUG, "up", venue_position=0, local_ts=NOON)
    assert fill(led, "late") is True                              # 5 Up, paid 5 at settlement
    corr = rows_of(led, "settlement_correction")
    assert len(corr) == 1 and corr[0]["cash_usd"] == "5"
    assert led.expected_cash() == Decimal("23")                   # 20 - 2 + 5


def test_cash_kinds_and_refs(tmp_path):
    led = Ledger(tmp_path)
    assert led.record_cash("20", kind="deposit", ref="t1", local_ts=NOON) is True
    assert led.record_cash("30", kind="deposit", ref="t1", local_ts=NOON) is False
    assert led.record_cash("-5", kind="withdrawal", ref="t2", local_ts=NOON) is True
    assert led.record_cash("0.10", kind="adjustment", ref="t3", local_ts=NOON) is True
    with pytest.raises(ValueError, match="does not fit kind"):
        led.record_cash("-1", kind="deposit", ref="t4")
    with pytest.raises(ValueError, match="does not fit kind"):
        led.record_cash("1", kind="withdrawal", ref="t5")
    assert led.expected_cash() == Decimal("15.10")


def test_daily_csv_columns_and_trading_day_boundary(tmp_path):
    led = Ledger(tmp_path)
    fill(led, "early", exchange_ts="2026-12-05T21:59:59.999999999Z")   # 16:59:59 ET, Dec 5
    fill(led, "cut", order_id="o2", exchange_ts="2026-12-05T22:00:00Z")  # 17:00:00 ET, Dec 6
    fill(led, "nots", order_id="o3", local_ts=NOON)                   # no venue time: Dec 5
    assert led.trading_day_of(datetime(2026, 12, 5, 16, 59, 59, tzinfo=ET).timestamp()) \
        == "2026-12-05"
    assert led.trading_day_of(datetime(2026, 12, 5, 17, 0, 0, tzinfo=ET).timestamp()) \
        == "2026-12-06"

    out = tmp_path / "dec5.csv"
    assert led.daily_csv("2026-12-05", out) == 2
    with open(out, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        assert reader.fieldnames == export.COLUMNS
        got = list(reader)
    assert [r["venue_fill_id"] for r in got] == ["nots", "early"]  # time order
    early = got[1]
    assert early["time_utc"].startswith("2026-12-05T21:59:59.99")
    assert early["trade_cash_usd"] == "-2.00" and early["cash_usd"] == "-2.00"
    assert early["busted"] == "0" and early["fee_mismatch"] == ""

    out6 = tmp_path / "dec6.csv"
    assert led.daily_csv("2026-12-06", out6) == 1
    with open(out6, newline="", encoding="utf-8") as f:
        assert [r["venue_fill_id"] for r in csv.DictReader(f)] == ["cut"]


def test_busts_appear_on_their_own_day_and_flag_the_fill(tmp_path):
    led = Ledger(tmp_path)
    fill(led, "cut", exchange_ts="2026-12-05T22:00:00Z")          # Dec 6
    led.record_bust("cut", "venue bust", local_ts=datetime(2026, 12, 6, 9, 0, tzinfo=ET)
                    .timestamp())
    out = tmp_path / "dec6.csv"
    led.daily_csv("2026-12-06", out)
    with open(out, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["row_type"] for r in rows] == ["fill", "bust"]
    assert rows[0]["busted"] == "1"
    assert rows[1]["qty"] == "-5" and Decimal(rows[1]["cash_usd"]) == 2


def test_day_start_is_a_parameter(tmp_path):
    led = Ledger(tmp_path, day_start="12:00")
    assert led.trading_day_of(datetime(2026, 12, 5, 16, 59, tzinfo=ET).timestamp()) \
        == "2026-12-06"
    assert led.trading_day_of(datetime(2026, 12, 5, 11, 59, tzinfo=ET).timestamp()) \
        == "2026-12-05"
    with pytest.raises(ValueError):
        Ledger(tmp_path, day_start="25:00")


def test_daily_summary_matches_the_csv_rows(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "a", price="0.40", qty="5", local_ts=NOON)          # trade -2.00
    fill(led, "b", order_id="o2", intent=SELL, side="ask", price="0.60", qty="2",
         liquidity="taker", fee_theta="0.0695", rebate_usd="0.02", local_ts=NOON)
    s = led.daily_summary("2026-12-05")
    assert s["fills"] == 2 and s["busts"] == 0
    assert s["contracts_traded"] == 7 and s["notional_usd"] == Decimal("3.20")
    assert s["fees_usd"] == Decimal("0.03") and s["rebates_usd"] == Decimal("0.02")
    assert s["net_fees_usd"] == Decimal("0.01")
    assert s["trade_cash_usd"] == Decimal("-0.80")
    assert s["cash_pnl_usd"] == Decimal("-0.81")
    assert s["transfers_usd"] == Decimal("20")
    assert s["cash_flow_usd"] == Decimal("19.19")
    # cash flow is trading P&L plus transfers and adjustments
    assert s["cash_flow_usd"] == s["cash_pnl_usd"] + s["transfers_usd"] + s["adjustments_usd"]


def test_torn_last_line_is_ignored_and_kept_aside(tmp_path):
    led = Ledger(tmp_path)
    led.record_cash("20", kind="deposit", ref="dep-1", local_ts=NOON)
    fill(led, "a")
    with open(led.path, "ab") as f:                               # a crash mid-write
        f.write(b'{"type":"fill","venue_fill_id":"b","pri')
    reopened = Ledger(tmp_path)
    assert len(reopened.rows()) == 2
    assert reopened.expected_cash() == Decimal("18")
    kept = list(tmp_path.glob("live_us.torn-*.bin"))
    assert len(kept) == 1 and kept[0].read_bytes().startswith(b'{"type":"fill"')
    assert fill(reopened, "b", order_id="o2") is True             # appends start a clean line
    final = Ledger(tmp_path)
    assert len(final.rows()) == 3 and final.position(SLUG) == 10
    assert led.path.read_bytes().endswith(b"\n")


def test_complete_line_that_does_not_parse_raises(tmp_path):
    led = Ledger(tmp_path)
    fill(led)
    with open(led.path, "ab") as f:
        f.write(b"this is not json\n")
    with pytest.raises(LedgerCorrupt):
        Ledger(tmp_path)


def test_every_fill_is_fsynced(tmp_path, monkeypatch):
    synced: list[int] = []
    real_fsync = os.fsync

    def spy(fd: int) -> None:
        synced.append(fd)
        real_fsync(fd)

    led = Ledger(tmp_path)
    monkeypatch.setattr(os, "fsync", spy)
    fill(led)
    assert len(synced) >= 1


def test_state_snapshot_is_stored_as_json(tmp_path):
    led = Ledger(tmp_path)
    fill(led, state={"p_fair": 0.5, "reservation": Decimal("0.4975"), "q_before": 0,
                     "nowcast": float("nan"), "nested": {"sigma_bp": [1.5, 2]}})
    assert Ledger(tmp_path).rows()[0]["state"] == {
        "p_fair": 0.5, "reservation": "0.4975", "q_before": 0, "nowcast": "nan",
        "nested": {"sigma_bp": [1.5, 2]}}
    with pytest.raises(TypeError):
        fill(led, "f2", order_id="o2", state={"x": object()})


def test_environment_name_selects_the_file(tmp_path):
    led = Ledger(tmp_path, environment="paper")
    assert led.path == tmp_path / "paper.jsonl"
    with pytest.raises(ValueError):
        Ledger(tmp_path, environment="Live US")


def test_fills_net_against_the_window_position_like_the_venue(tmp_path):
    """Live run 20261207T223754Z-40866: long 1 at 0.26, then a BUY_SHORT ask at 0.30 closed it.
    The venue moved +0.04 in all; intent-based cash booked -0.96 and the net-zero settlement
    paid nothing, leaving the ledger $1 short."""
    led = Ledger(tmp_path)
    fill(led, "b", price="0.26", qty="1")
    fill(led, "a", intent=SHORT_BUY, side="ask", price="0.30", qty="1")
    assert led.expected_cash() == Decimal("0.04")
    led.record_settlement(SLUG, "down", venue_position=0, local_ts=NOON)
    assert led.expected_cash() == Decimal("0.04")
    # beyond flat it opens: short 1 then a 3-lot bid at 0.40 closes 1 (+0.60), opens 2 (-0.80)
    led2 = Ledger(tmp_path / "2")
    fill(led2, "s", intent=SHORT_BUY, side="ask", price="0.50", qty="1")
    fill(led2, "b", price="0.40", qty="3")
    assert led2.expected_cash() == Decimal("-0.50") + Decimal("0.60") - Decimal("0.80")
