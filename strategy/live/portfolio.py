"""Portfolio balance and historic P&L for the dashboard (plan 7.8).

Pure functions and a small memo. No I/O and no clock: the app passes in its cash, positions,
books and the ledger's rows. Units are USD. Positions are net contracts in Up terms: q > 0 is
long Up, q < 0 is short Up (holding Down). A mid is an Up price in [0, 1].

Open positions are marked at the Up mid:

    mark_value(q, mid) = q * mid              if q > 0   (pays 1 per contract if Up wins)
                       = abs(q) * (1 - mid)   if q < 0   (Down pays 1 per contract if Down wins)
                       = 0                    if q == 0

    unrealized = sum of mark_value over the open positions
    balance    = cash + unrealized

Realized P&L is the ledger's own cash, less the capital moved in and out:

    realized = sum of cash_usd over every ledger row, except
               - balance rows (they carry no cash), and
               - cash rows of kind deposit or withdrawal (capital, not P&L).

That is `Ledger.expected_cash()` minus the net deposits. It holds trade cash with fee and rebate
(fill), the reversal of a busted fill (bust), settlement payouts (settlement), settlement
corrections, and cash adjustments (a cash row of kind adjustment counts as P&L).

    total = realized + unrealized

When the ledger holds a venue balance row, P&L is anchored on the venue instead (2026-12-09):

    total    = balance - first venue balance in the ledger - net deposits after that row
    realized = total - unrealized

The ledger's own cash sum drifts from the venue by every fee or netting the app booked wrong (a
flatten that filled as maker was booked with a taker fee), so it is kept as `ledger_realized`,
and `ledger_gap` = venue total - ledger total shows the drift.

Why this is the P&L: a buy's cash stays in `realized` as a negative, and the contracts it bought
come back in `unrealized` at their mid. A settled window is in `realized` at its payout and has
no open position. The ledger's cash is deposits + realized, so balance - deposits = total.
"""

from __future__ import annotations

import math
import numbers
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import datetime
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

ZERO = Decimal(0)
CAPITAL_KINDS = ("deposit", "withdrawal")
DISPLAY_TZ = "America/New_York"   # the ledger's default trading-day zone


def usable_mid(mid: object) -> float | None:
    """The mid as a float in [0, 1], or None when it is missing, not finite or out of range.

    A non-finite value never reaches the snapshot: the page parses it as JSON."""
    if not isinstance(mid, numbers.Real) or isinstance(mid, bool):
        return None
    m = float(mid)
    return m if math.isfinite(m) and 0.0 <= m <= 1.0 else None


def mark_value(q: float, mid: float) -> float:
    """Value in USD of `q` net contracts (Up terms) at the Up price `mid` (see module doc)."""
    if q > 0:
        return q * mid
    if q < 0:
        return -q * (1.0 - mid)
    return 0.0


def last_known_mid(history: Sequence[tuple[float, float | None]]) -> float | None:
    """The newest usable mid in a (receive time, mid) history, oldest first (VenueBooks.mids)."""
    for _, mid in reversed(history):
        m = usable_mid(mid)
        if m is not None:
            return m
    return None


def open_positions(q: Mapping[str, float], rolled: Mapping[str, Any],
                   settle_due: Mapping[str, Any]) -> dict[str, float]:
    """The positions still open: nonzero, and not in a rolled window whose settlement has been
    booked. `rolled` is the app's past windows and `settle_due` the windows awaiting their
    settlement, so a rolled window that is no longer due has settled and pays out in the cash
    already. Marking it again would count the payout twice."""
    settled = set(rolled) - set(settle_due)
    return {s: float(v) for s, v in q.items() if v and s not in settled}


def portfolio(cash: float | None, positions: Mapping[str, float],
              mids: Mapping[str, float | None], last_mids: Mapping[str, float] | None = None,
              *, ledger: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """The portfolio view: balance, open-position marks and, with `ledger` (ledger_pnl's
    result), realized and total P&L.

    `mids` holds each slug's current Up mid, None when its book is missing or one-sided.
    `last_mids` holds the last mid the app saw for a slug. A position with no current mid
    is marked at the last one if there is one, else at value 0 (never better than it is:
    a mid of 0 would value a short at its maximum), and every such mark sets `stale`.
    `cash` None leaves the balance None (no venue balance read yet).
    """
    marks: dict[str, dict[str, Any]] = {}
    unrealized = 0.0
    stale = False
    for slug in sorted(positions):
        q = float(positions[slug])
        if q == 0:
            continue
        mid = usable_mid(mids.get(slug))
        source = "book"
        if mid is None:
            stale = True
            last = usable_mid((last_mids or {}).get(slug))
            mid, source = (last, "last") if last is not None else (None, "none")
        v = 0.0 if mid is None else mark_value(q, mid)
        marks[slug] = {"q": q, "mid": mid, "value": round(v, 6), "source": source}
        unrealized += v
    out: dict[str, Any] = {
        "cash": None if cash is None else round(float(cash), 6),
        "unrealized": round(unrealized, 6),
        "balance": None if cash is None else round(float(cash) + unrealized, 6),
        "positions": marks,
        "stale": stale,
        "realized": None, "total": None, "fills": None, "since": None,
        "ledger_realized": None, "ledger_gap": None,
    }
    if ledger is not None:
        ledger_total = ledger["realized"] + unrealized
        out["ledger_realized"] = ledger["realized"]
        out["realized"] = ledger["realized"]
        out["total"] = round(ledger_total, 6)
        first = ledger.get("first_balance")
        if cash is not None and first is not None:
            moved = ledger.get("capital_after_first_balance", 0.0)
            total = float(cash) + unrealized - first - moved
            out["total"] = round(total, 6)
            out["realized"] = round(total - unrealized, 6)
            out["ledger_gap"] = round(total - ledger_total, 6)
        out["fills"] = ledger["fills"]
        out["since"] = ledger["since"]
    return out


def ledger_pnl(rows: Iterable[Mapping[str, Any]], *, tz: str = DISPLAY_TZ) -> dict[str, Any]:
    """Historic P&L from the ledger's rows (`Ledger.rows()`, in file order). See the module doc
    for `realized`. `fills` counts fill rows whose venue fill id no bust reversed, so a
    correction counts once (its replacement). `since` is the calendar date, in `tz`, of the
    first row (`first_ts` its epoch seconds), or None for an empty ledger. `capital` is the
    net deposits and withdrawals that realized leaves out."""
    rows = list(rows)
    first_i = next((i for i, r in enumerate(rows)
                    if r.get("type") == "balance" and r.get("balance_usd") is not None), None)
    first_balance = None if first_i is None else Decimal(str(rows[first_i]["balance_usd"]))
    capital_after = sum((Decimal(str(r["cash_usd"])) for r in rows[(first_i or 0) + 1:]
                         if r.get("type") == "cash" and r.get("kind") in CAPITAL_KINDS
                         and "cash_usd" in r), ZERO)
    busted = {r["venue_fill_id"] for r in rows if r.get("type") == "bust"}
    realized = ZERO
    capital = ZERO
    fills = 0
    for r in rows:
        t = r.get("type")
        if t == "balance" or "cash_usd" not in r:
            continue
        amount = Decimal(str(r["cash_usd"]))
        if t == "cash" and r.get("kind") in CAPITAL_KINDS:
            capital += amount
            continue
        realized += amount
        if t == "fill" and r["venue_fill_id"] not in busted:
            fills += 1
    first_ts = rows[0].get("local_ts") if rows else None
    since = None
    if first_ts is not None:
        since = datetime.fromtimestamp(float(first_ts), ZoneInfo(tz)).date().isoformat()
    return {"realized": round(float(realized), 6), "capital": round(float(capital), 6),
            "fills": fills, "first_ts": None if first_ts is None else float(first_ts),
            "since": since,
            "first_balance": None if first_balance is None else round(float(first_balance), 6),
            "capital_after_first_balance": round(float(capital_after), 6)}


class PnlCache:
    """A one-slot memo for `ledger_pnl`. `get(key, compute)` recomputes only when `key` changes.

    The app keys it on the ledger file's (path, size). The ledger is append-only, so the size
    changes exactly when a row is appended, and a snapshot poll does not reread every row. A
    None key always recomputes."""

    def __init__(self) -> None:
        self._key: object = None
        self._value: dict[str, Any] | None = None

    def get(self, key: object, compute: Callable[[], dict[str, Any]]) -> dict[str, Any]:
        if key is None:
            return compute()
        if self._value is None or key != self._key:
            self._value = compute()
            self._key = key
        return self._value
