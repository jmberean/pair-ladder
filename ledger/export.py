"""Trading days, and the daily CSV and summary of the ledger (plan 7.8, section 16).

A trading day runs from `day_start` (17:00 ET) to the same time the next day and takes the
date it ends on, as recorder/tns.py does: 16:59:59 ET on 2026-12-05 is in "2026-12-05", and
17:00:00 ET is in "2026-12-06".

A row sits on the day of its own time: a fill on its exchange time (local time when the venue
gave none), a settlement on its window end, every other row on local time. A bust sits on the
day it was recorded, so each day's cash column adds up to the cash the ledger booked that day.
"""

from __future__ import annotations

import csv
import os
import re
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

ZERO = Decimal(0)
DayOf = Callable[[float], str]

COLUMNS = [
    "row_type", "seq", "trading_day", "time_utc", "local_time_utc", "exchange_time_utc",
    "kind", "venue_fill_id", "ref", "order_id", "market_slug", "window_start_utc",
    "window_end_utc", "k", "intent", "side", "price", "qty", "liquidity", "notional_usd",
    "fee_usd", "fee_expected_usd", "fee_source", "fee_mismatch", "rebate_usd",
    "trade_cash_usd", "outcome", "position", "balance_usd", "cash_usd", "busted", "reason",
]

_HHMM = re.compile(r"([01]\d|2[0-3]):([0-5]\d)")
_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_day_start(day_start: str) -> tuple[int, int]:
    m = _HHMM.fullmatch(day_start)
    if m is None:
        raise ValueError(f"day_start {day_start!r}: expected HH:MM on a 24-hour clock")
    return int(m.group(1)), int(m.group(2))


def trading_day(ts: float, *, day_start: str = "17:00", tz: str = "America/New_York") -> str:
    """YYYY-MM-DD of the trading day that contains the instant `ts` (epoch seconds)."""
    hour, minute = parse_day_start(day_start)
    local = datetime.fromtimestamp(ts, ZoneInfo(tz))
    cut = local.replace(hour=hour, minute=minute, second=0, microsecond=0)
    day = local.date() + timedelta(days=1) if local >= cut else local.date()
    return day.isoformat()


def utc_iso(ts: float | None) -> str:
    if ts is None:
        return ""
    return datetime.fromtimestamp(float(ts), UTC).isoformat(timespec="microseconds").replace(
        "+00:00", "Z")


def fmt(d: Decimal) -> str:
    return "0" if d == 0 else format(d, "f")


def _flag(v: bool | None) -> str:
    return "" if v is None else ("1" if v else "0")


def row_time(r: Mapping[str, Any]) -> float:
    """The instant that places a row on a trading day."""
    if r["type"] == "fill" and r.get("exchange_epoch") is not None:
        return float(r["exchange_epoch"])
    if r["type"] == "settlement" and r.get("window_end") is not None:
        return float(r["window_end"])
    return float(r["local_ts"])


def day_rows(rows: Iterable[Mapping[str, Any]], date: str,
             day_of: DayOf) -> list[Mapping[str, Any]]:
    """Rows on trading day `date` (YYYY-MM-DD), in time order then ledger order."""
    if not _DATE.fullmatch(date):
        raise ValueError(f"date {date!r}: expected YYYY-MM-DD")
    picked = [(row_time(r), r) for r in rows if day_of(row_time(r)) == date]
    picked.sort(key=lambda x: (x[0], x[1]["seq"]))
    return [r for _, r in picked]


def _csv_row(r: Mapping[str, Any], date: str, busted: set[str]) -> dict[str, str]:
    t = r["type"]
    out = dict.fromkeys(COLUMNS, "")
    out.update(row_type=t, seq=r["seq"], trading_day=date, time_utc=utc_iso(row_time(r)),
               local_time_utc=utc_iso(r.get("local_ts")),
               exchange_time_utc=utc_iso(r.get("exchange_epoch")))
    if t in ("fill", "bust"):
        p, q = Decimal(r["price"]), Decimal(r["qty"])
        out.update(venue_fill_id=r["venue_fill_id"], order_id=r["order_id"],
                   market_slug=r["market_slug"], intent=r["intent"], side=r["side"],
                   price=r["price"], qty=r["qty"], liquidity=r["liquidity"],
                   notional_usd=fmt(p * q), fee_usd=r["fee_usd"], rebate_usd=r["rebate_usd"],
                   trade_cash_usd=r["trade_cash_usd"], cash_usd=r["cash_usd"],
                   window_start_utc=utc_iso(r.get("window_start")),
                   window_end_utc=utc_iso(r.get("window_end")), k=r.get("k") or "")
        if t == "fill":
            out.update(ref=r.get("corrects") or "",
                       fee_expected_usd=r.get("fee_expected_usd") or "",
                       fee_source=r["fee_source"], fee_mismatch=_flag(r["fee_mismatch"]),
                       busted=_flag(r["venue_fill_id"] in busted))
        else:
            out.update(ref=r["venue_fill_id"], reason=r["reason"])
    elif t in ("settlement", "settlement_correction"):
        out.update(market_slug=r["market_slug"], outcome=r["outcome"], position=r["position"],
                   window_start_utc=utc_iso(r.get("window_start")),
                   window_end_utc=utc_iso(r.get("window_end")), cash_usd=r["cash_usd"],
                   reason=r.get("reason", ""))
    elif t == "cash":
        out.update(kind=r["kind"], ref=r["ref"], cash_usd=r["cash_usd"])
    elif t == "balance":
        out.update(balance_usd=r["balance_usd"])
    return out


def csv_rows(rows: Iterable[Mapping[str, Any]], date: str, day_of: DayOf) -> list[dict[str, str]]:
    """The CSV lines of trading day `date`. A fill is flagged busted if any bust row in the
    whole ledger reverses it, so a day's file shows fills busted later."""
    rows = list(rows)
    busted = {r["venue_fill_id"] for r in rows if r["type"] == "bust"}
    return [_csv_row(r, date, busted) for r in day_rows(rows, date, day_of)]


def write_csv(lines: list[dict[str, str]], path: str | Path) -> int:
    """Write the CSV with its header (atomically, through a temporary file). Returns the rows."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS)
        w.writeheader()
        w.writerows(lines)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)
    return len(lines)


def summary(rows: Iterable[Mapping[str, Any]], date: str, day_of: DayOf) -> dict[str, Any]:
    """Fees, rebates and cash P&L of trading day `date`, from the same rows as the CSV.

    Trade rows are fills and busts (a bust reverses its fill). cash_pnl_usd is the day's
    trading cash: trade cash, minus fees, plus rebates, plus settlement payouts. It leaves
    out transfers and adjustments, and it counts a position at cost until it settles.
    cash_flow_usd is every cash row, so it equals cash_pnl plus transfers and adjustments.
    """
    picked = day_rows(list(rows), date, day_of)
    trades = [r for r in picked if r["type"] in ("fill", "bust")]

    def total(rs: list[Mapping[str, Any]], key: str) -> Decimal:
        return sum((Decimal(r[key]) for r in rs), ZERO)

    fees = total(trades, "fee_usd")
    rebates = total(trades, "rebate_usd")
    trade_cash = total(trades, "trade_cash_usd")
    payouts = sum((Decimal(r["cash_usd"]) for r in picked
                   if r["type"] in ("settlement", "settlement_correction")), ZERO)
    transfers = sum((Decimal(r["cash_usd"]) for r in picked
                     if r["type"] == "cash" and r["kind"] in ("deposit", "withdrawal")), ZERO)
    adjustments = sum((Decimal(r["cash_usd"]) for r in picked
                       if r["type"] == "cash" and r["kind"] == "adjustment"), ZERO)
    cash_flow = sum((Decimal(r["cash_usd"]) for r in picked if "cash_usd" in r), ZERO)
    return {
        "trading_day": date,
        "fills": sum(1 for r in picked if r["type"] == "fill"),
        "busts": sum(1 for r in picked if r["type"] == "bust"),
        "fee_mismatches": sum(1 for r in picked if r["type"] == "fill" and r["fee_mismatch"]),
        "contracts_traded": total(trades, "qty"),
        "notional_usd": sum((Decimal(r["price"]) * Decimal(r["qty"]) for r in trades), ZERO),
        "fees_usd": fees,
        "rebates_usd": rebates,
        "net_fees_usd": fees - rebates,
        "trade_cash_usd": trade_cash,
        "payouts_usd": payouts,
        "cash_pnl_usd": trade_cash - fees + rebates + payouts,
        "transfers_usd": transfers,
        "adjustments_usd": adjustments,
        "cash_flow_usd": cash_flow,
    }
