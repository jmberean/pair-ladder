"""Append-only ledger of fills, settlements and cash for one trading environment (plan 7.8).

One JSON object per line in `<directory>/<environment>.jsonl` (default
`data/live_us/ledger/live_us.jsonl`). Each row is written with one `write` and an `fsync`
before its method returns. Nothing is rewritten or deleted. A correction is a new row:

- bust: reverses a fill. Its amounts are the fill's, negated, so sums give the booked result.
- settlement_correction: the change in a window's payout after a bust or a late fill.
- replacement fill: `record_correction` busts a fill and records its replacement, which
  points back to the original through `corrects`.

Cash in USD (positive is into the account), per row (`cash_usd`):

- fill: trade cash - fee + rebate. Trade cash on the Up price p and quantity q:
  BUY_LONG -p q, SELL_LONG +p q, SELL_SHORT +(1 - p) q, BUY_SHORT -(1 - p) q.
- bust: the fill's cash reversed.
- settlement: the payout, the held side's contracts at 1 each if its outcome won.
- settlement_correction: the change in that payout.
- cash: a deposit, withdrawal or adjustment.
- balance: a venue balance snapshot. It carries no cash.

`expected_cash()` is the sum of cash_usd over all rows. Money and contracts are Decimal in
memory and decimal strings on disk, so no cent passes through a float. Callers may pass
float, int, str or Decimal (converted through str).

Fees: a maker pays none (plan 4.3). A taker's expected fee is `ledger.fees.us_taker_fee`
rounded to the cent per order, with banker's rounding: the fee of this fill is the order's
rounded fee after this fill minus the rounded fee before it, so the fills of one order sum to
the per-order fee. A venue-reported fee is what was charged; `fee_mismatch` marks a
difference from the expected fee above `fee_tol_usd`.

Crash safety: a row not yet terminated by a newline was never returned from its method, so
on open it is moved to `<environment>.torn-<ns>.bin` next to the file and dropped. The venue
replays such a fill at reconciliation. A complete line that does not parse raises
LedgerCorrupt: the ledger never guesses at a damaged row.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import numbers
import os
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import asdict, is_dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from ledger import export
from ledger.fees import us_taker_fee

log = logging.getLogger(__name__)

DEFAULT_DIR = Path("data/live_us/ledger")
DEFAULT_ENVIRONMENT = "live_us"
DEFAULT_FEE_TOL = Decimal("0.005")
INTENT_SIDE = {
    "ORDER_INTENT_BUY_LONG": "bid",
    "ORDER_INTENT_SELL_SHORT": "bid",
    "ORDER_INTENT_SELL_LONG": "ask",
    "ORDER_INTENT_BUY_SHORT": "ask",
}
MAKER, TAKER = "maker", "taker"
OUTCOMES = ("up", "down")
CASH_KINDS = ("deposit", "withdrawal", "adjustment")
ZERO = Decimal(0)
ONE = Decimal(1)

Num = float | int | str | Decimal


class LedgerError(Exception):
    """Base class of ledger errors."""


class LedgerCorrupt(LedgerError):
    """A complete line of the file does not parse or breaks an invariant."""


class UnknownFill(LedgerError):
    """A bust or correction names a fill the ledger has not recorded."""


class LedgerConflict(LedgerError):
    """A repeated id arrives with different terms, or a settled window with another outcome."""


# ---- value helpers -----------------------------------------------------------------------

def _d(v: Num, name: str) -> Decimal:
    if isinstance(v, bool):
        raise ValueError(f"{name}: a bool is not a number")
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError) as e:
        raise ValueError(f"{name}: not a number: {v!r}") from e
    if not d.is_finite():
        raise ValueError(f"{name}: not finite: {v!r}")
    return d


def _s(d: Decimal) -> str:
    return "0" if d == 0 else format(d, "f")


def _f(v: float | None) -> float | None:
    return None if v is None else float(v)


def _now(local_ts: float | None) -> float:
    return time.time() if local_ts is None else float(local_ts)


def _nonempty(v: object, name: str) -> str:
    if not isinstance(v, str) or not v.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return v


_RFC3339 = re.compile(
    r"(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?([Zz]|[+-]\d{2}:?\d{2})?")


def parse_exchange_ts(ts: str) -> float:
    """Epoch seconds of an RFC 3339 venue timestamp. Nanoseconds are cut to microseconds;
    a missing offset means UTC."""
    m = _RFC3339.fullmatch(ts.strip())
    if m is None:
        raise ValueError(f"exchange_ts {ts!r}: not an RFC 3339 timestamp")
    date, clock, frac, tz = m.groups()
    if tz is None or tz in ("Z", "z"):
        tz = "+00:00"
    elif ":" not in tz:
        tz = f"{tz[:3]}:{tz[3:]}"
    base = datetime.fromisoformat(f"{date}T{clock}{tz}")
    micro = int((frac or "0")[:6].ljust(6, "0"))
    return base.timestamp() + micro / 1e6


def _exchange(ts: str | float | None) -> tuple[str | None, float | None]:
    if ts is None:
        return None, None
    if isinstance(ts, str):
        return ts, parse_exchange_ts(ts)
    return None, float(ts)


def _jsonable(v: Any) -> Any:
    """A JSON-safe copy of an opaque state snapshot. Decimal becomes its string, a non-finite
    float its string, a dataclass a dict. Anything else raises TypeError."""
    if v is None or isinstance(v, bool | str):
        return v
    if isinstance(v, numbers.Integral):
        return int(v)
    if isinstance(v, numbers.Real):
        f = float(v)
        return f if math.isfinite(f) else str(f)
    if isinstance(v, Decimal):
        return _s(v)
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, list | tuple):
        return [_jsonable(x) for x in v]
    if is_dataclass(v) and not isinstance(v, type):
        return _jsonable(asdict(v))
    if isinstance(v, datetime):
        return v.isoformat()
    raise TypeError(f"state value of type {type(v).__name__} is not recordable")


def _netted_trade_cash(q_before: Decimal, side: str, p: Decimal, q: Decimal) -> Decimal:
    """Cash the venue moves for a fill, given the window's net Up position before it.

    The venue nets opposite positions in a market whatever the order's intent: a buy of Up
    while short releases $1 margin per contract closed (+(1 - p)), a sale of Up while long is
    +p; only the part beyond flat opens a position (-p long, -(1 - p) short). Same rule as
    strategy.live.cash.position_flow (Dec 7 live runs 20261207T174826Z-19848 and
    20261207T223754Z-40866; intent-based cash left the ledger $1 off per netted contract,
    because the settlement pays only the net position)."""
    if side == "bid":
        close = min(q, max(ZERO, -q_before))
        return close * (ONE - p) - (q - close) * p
    close = min(q, max(ZERO, q_before))
    return close * p - (q - close) * (ONE - p)


def _payout(position: Decimal, outcome: str) -> Decimal:
    """The held side's contracts at 1 each if its outcome won (Up terms; long is positive)."""
    return max(position, ZERO) if outcome == "up" else max(-position, ZERO)


def _same_fill(a: Mapping[str, Any], b: Mapping[str, Any]) -> bool:
    return (a["order_id"] == b["order_id"] and a["market_slug"] == b["market_slug"]
            and a["intent"] == b["intent"] and a["side"] == b["side"]
            and a["liquidity"] == b["liquidity"]
            and Decimal(a["price"]) == Decimal(b["price"])
            and Decimal(a["qty"]) == Decimal(b["qty"]))


def _fsync_dir(directory: Path) -> None:
    with contextlib.suppress(OSError):
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_durable(path: Path, data: bytes) -> None:
    with open(path, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


# ---- the ledger --------------------------------------------------------------------------

class Ledger:
    """The append-only ledger of one trading environment.

    `directory` holds `<environment>.jsonl`. `day_start` and `tz` set the trading day for the
    CSV and summary (17:00 America/New_York by default). `fee_tol_usd` is the fee mismatch
    tolerance. Methods are thread-safe within one process. Use one writer per file.
    """

    def __init__(self, directory: str | Path = DEFAULT_DIR,
                 environment: str = DEFAULT_ENVIRONMENT, *, day_start: str = "17:00",
                 tz: str = "America/New_York", fee_tol_usd: Num = DEFAULT_FEE_TOL) -> None:
        if not re.fullmatch(r"[a-z0-9_-]+", environment):
            raise ValueError(f"environment {environment!r}: use lowercase letters, digits, _ "
                             "and -")
        export.trading_day(0.0, day_start=day_start, tz=tz)  # validates the boundary
        self.directory = Path(directory)
        self.environment = environment
        self.path = self.directory / f"{environment}.jsonl"
        self.day_start, self.tz = day_start, tz
        self.fee_tol = _d(fee_tol_usd, "fee_tol_usd")
        self._lock = threading.RLock()
        self._rows: list[dict[str, Any]] = []
        self._fills: dict[str, dict[str, Any]] = {}
        self._busted: set[str] = set()
        self._by_order: dict[str, list[str]] = {}
        self._by_slug: dict[str, list[str]] = {}
        self._settled: dict[str, dict[str, Any]] = {}
        self._booked_payout: dict[str, Decimal] = {}
        self._cash_refs: set[str] = set()
        self._load()

    # ---- file ----------------------------------------------------------------------------

    def _load(self) -> None:
        self.directory.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self.path.touch()
            _fsync_dir(self.directory)
            return
        data = self.path.read_bytes()
        cut = data.rfind(b"\n") + 1
        if cut < len(data):
            torn = self.path.with_name(f"{self.path.stem}.torn-{time.time_ns()}.bin")
            _write_durable(torn, data[cut:])
            with open(self.path, "r+b") as f:
                f.truncate(cut)
                f.flush()
                os.fsync(f.fileno())
            log.warning("ledger %s: dropped %d unterminated bytes, kept in %s",
                        self.path, len(data) - cut, torn)
        for n, line in enumerate(data[:cut].split(b"\n")[:-1], start=1):
            try:
                row = json.loads(line)
            except ValueError as e:
                raise LedgerCorrupt(f"{self.path}: line {n} does not parse: {e}") from e
            self._apply(row)

    def _commit(self, row: dict[str, Any]) -> None:
        """Append one row, fsync it, then fold it into memory. A failed write is truncated
        away so the next append cannot start mid-line."""
        row["seq"] = len(self._rows) + 1
        row["written_ts"] = time.time()
        line = json.dumps(row, sort_keys=True, separators=(",", ":"),
                          allow_nan=False).encode() + b"\n"
        with open(self.path, "ab") as f:
            f.seek(0, os.SEEK_END)
            start = f.tell()
            try:
                f.write(line)
                f.flush()
                os.fsync(f.fileno())
            except BaseException:
                with contextlib.suppress(OSError):
                    f.truncate(start)
                raise
        self._apply(row)

    def _apply(self, row: dict[str, Any]) -> None:
        t = row.get("type")
        if t == "fill":
            fid = row["venue_fill_id"]
            if fid in self._fills:
                raise LedgerCorrupt(f"{self.path}: fill {fid} recorded twice")
            self._fills[fid] = row
            self._by_order.setdefault(row["order_id"], []).append(fid)
            self._by_slug.setdefault(row["market_slug"], []).append(fid)
        elif t == "bust":
            if row["venue_fill_id"] not in self._fills:
                raise LedgerCorrupt(f"{self.path}: bust of unknown fill {row['venue_fill_id']}")
            self._busted.add(row["venue_fill_id"])
        elif t == "settlement":
            slug = row["market_slug"]
            if slug in self._settled:
                raise LedgerCorrupt(f"{self.path}: window {slug} settled twice")
            self._settled[slug] = row
            self._booked_payout[slug] = Decimal(row["cash_usd"])
        elif t == "settlement_correction":
            slug = row["market_slug"]
            if slug not in self._settled:
                raise LedgerCorrupt(f"{self.path}: correction for unsettled window {slug}")
            self._booked_payout[slug] += Decimal(row["cash_usd"])
        elif t == "cash":
            if row["ref"] in self._cash_refs:
                raise LedgerCorrupt(f"{self.path}: cash ref {row['ref']} recorded twice")
            self._cash_refs.add(row["ref"])
        elif t != "balance":
            raise LedgerCorrupt(f"{self.path}: unknown row type {t!r}")
        self._rows.append(row)

    # ---- derived state -------------------------------------------------------------------

    def _open_qty_of_order(self, order_id: str) -> Decimal:
        return sum((Decimal(self._fills[f]["qty"]) for f in self._by_order.get(order_id, ())
                    if f not in self._busted), ZERO)

    def _position(self, slug: str) -> Decimal:
        pos = ZERO
        for fid in self._by_slug.get(slug, ()):
            if fid in self._busted:
                continue
            f = self._fills[fid]
            q = Decimal(f["qty"])
            pos += q if f["side"] == "bid" else -q
        return pos

    def _require(self, venue_fill_id: str) -> dict[str, Any]:
        f = self._fills.get(venue_fill_id)
        if f is None:
            raise UnknownFill(venue_fill_id)
        return f

    def _bust_row(self, f: Mapping[str, Any], reason: str, local_ts: float | None) -> dict:
        return {
            "type": "bust", "venue_fill_id": f["venue_fill_id"],
            "reason": _nonempty(reason, "reason"), "order_id": f["order_id"],
            "market_slug": f["market_slug"], "intent": f["intent"], "side": f["side"],
            "liquidity": f["liquidity"], "price": f["price"],
            "qty": _s(-Decimal(f["qty"])),
            "window_start": f["window_start"], "window_end": f["window_end"], "k": f["k"],
            "exchange_epoch": None, "local_ts": _now(local_ts),
            "fee_usd": _s(-Decimal(f["fee_usd"])),
            "rebate_usd": _s(-Decimal(f["rebate_usd"])),
            "trade_cash_usd": _s(-Decimal(f["trade_cash_usd"])),
            "cash_usd": _s(-Decimal(f["cash_usd"])),
        }

    def _sync_payout(self, slug: str, reason: str) -> None:
        """Book the change in a settled window's payout, if its position moved."""
        s = self._settled.get(slug)
        if s is None:
            return
        pos = self._position(slug)
        want = _payout(pos, s["outcome"])
        have = self._booked_payout[slug]
        if want != have:
            self._commit({
                "type": "settlement_correction", "market_slug": slug, "outcome": s["outcome"],
                "window_start": s["window_start"], "window_end": s["window_end"],
                "position": _s(pos), "reason": reason, "local_ts": time.time(),
                "cash_usd": _s(want - have),
            })

    # ---- writes --------------------------------------------------------------------------

    def record_fill(self, venue_fill_id: str, *, order_id: str, market_slug: str, intent: str,
                    side: str, price: Num, qty: Num, liquidity: str,
                    fee_theta: Num | None = None, venue_fee_usd: Num | None = None,
                    rebate_usd: Num = 0, exchange_ts: str | float | None = None,
                    local_ts: float | None = None, window_start: float | None = None,
                    window_end: float | None = None, k: Num | None = None,
                    venue_price: Num | None = None,
                    state: Mapping[str, Any] | None = None) -> bool:
        """Record one fill. Returns True if written, False if this venue fill id is already
        recorded (replays are ignored, busted fills stay busted).

        price is the Up price; side is "bid" or "ask" in Up terms and must match the intent
        (BUY_LONG and SELL_SHORT are bid, SELL_LONG and BUY_SHORT are ask). liquidity is
        "maker" or "taker". fee_theta is the taker Theta from market metadata. A taker fill
        needs fee_theta or venue_fee_usd. venue_price is the venue's own price for the order,
        kept for audit. state is an opaque JSON-safe snapshot of the quote and model state.

        A repeated id with different order, market, intent, side, liquidity, price or qty
        raises LedgerConflict.
        """
        with self._lock:
            row = self._fill_row(
                venue_fill_id, order_id=order_id, market_slug=market_slug, intent=intent,
                side=side, price=price, qty=qty, liquidity=liquidity, fee_theta=fee_theta,
                venue_fee_usd=venue_fee_usd, rebate_usd=rebate_usd, exchange_ts=exchange_ts,
                local_ts=local_ts, window_start=window_start, window_end=window_end, k=k,
                venue_price=venue_price, state=state)
            prior = self._fills.get(venue_fill_id)
            if prior is not None:
                if _same_fill(prior, row):
                    # a retry after _sync_payout failed must still book the correction
                    # (idempotent when nothing is owed)
                    self._sync_payout(market_slug, "fill after settlement")
                    return False
                raise LedgerConflict(f"fill {venue_fill_id} is recorded with other terms")
            self._commit(row)
            self._sync_payout(market_slug, "fill after settlement")
            return True

    def _fill_row(self, venue_fill_id: str, *, order_id: str, market_slug: str, intent: str,
                  side: str, price: Num, qty: Num, liquidity: str,
                  fee_theta: Num | None = None, venue_fee_usd: Num | None = None,
                  rebate_usd: Num = 0, exchange_ts: str | float | None = None,
                  local_ts: float | None = None, window_start: float | None = None,
                  window_end: float | None = None, k: Num | None = None,
                  venue_price: Num | None = None, state: Mapping[str, Any] | None = None,
                  corrects: str | None = None) -> dict[str, Any]:
        _nonempty(venue_fill_id, "venue_fill_id")
        _nonempty(order_id, "order_id")
        _nonempty(market_slug, "market_slug")
        if intent not in INTENT_SIDE:
            raise ValueError(f"intent {intent!r} is not a US order intent")
        if side != INTENT_SIDE[intent]:
            raise ValueError(f"side {side!r} does not match intent {intent} (Up terms)")
        if liquidity not in (MAKER, TAKER):
            raise ValueError(f"liquidity {liquidity!r}: expected 'maker' or 'taker'")
        p, q = _d(price, "price"), _d(qty, "qty")
        if not ZERO < p < ONE:
            raise ValueError(f"price {p} must lie strictly between 0 and 1 (Up terms)")
        if q <= 0:
            raise ValueError(f"qty {q} must be positive")
        rebate = _d(rebate_usd, "rebate_usd")
        if rebate < 0:
            raise ValueError("rebate_usd must not be negative")
        venue_fee = None if venue_fee_usd is None else _d(venue_fee_usd, "venue_fee_usd")
        if venue_fee is not None and venue_fee < 0:
            raise ValueError("venue_fee_usd must not be negative")
        theta = None if fee_theta is None else _d(fee_theta, "fee_theta")
        raw_ts, ex_epoch = _exchange(exchange_ts)

        expected: Decimal | None
        if liquidity == MAKER:
            expected = ZERO
        elif theta is not None:
            before = self._open_qty_of_order(order_id)
            expected = us_taker_fee(theta, before + q, p) - us_taker_fee(theta, before, p)
        else:
            expected = None
        fee = venue_fee if venue_fee is not None else expected
        if fee is None:
            raise ValueError("a taker fill needs fee_theta or venue_fee_usd")
        mismatch = (None if venue_fee is None or expected is None
                    else abs(venue_fee - expected) > self.fee_tol)
        trade = _netted_trade_cash(self._position(market_slug), side, p, q)
        return {
            "type": "fill", "venue_fill_id": venue_fill_id, "order_id": order_id,
            "market_slug": market_slug, "intent": intent, "side": side, "liquidity": liquidity,
            "price": _s(p), "qty": _s(q),
            "venue_price": None if venue_price is None else _s(_d(venue_price, "venue_price")),
            "exchange_ts": raw_ts, "exchange_epoch": ex_epoch, "local_ts": _now(local_ts),
            "window_start": _f(window_start), "window_end": _f(window_end),
            "k": None if k is None else _s(_d(k, "k")),
            "fee_theta": None if theta is None else _s(theta),
            "fee_expected_usd": None if expected is None else _s(expected),
            "fee_venue_usd": None if venue_fee is None else _s(venue_fee),
            "fee_usd": _s(fee), "fee_source": "venue" if venue_fee is not None else "computed",
            "fee_mismatch": mismatch, "rebate_usd": _s(rebate), "trade_cash_usd": _s(trade),
            "cash_usd": _s(trade - fee + rebate), "corrects": corrects,
            "state": None if state is None else _jsonable(state),
        }

    def record_bust(self, venue_fill_id: str, reason: str, *,
                    local_ts: float | None = None) -> bool:
        """Bust a recorded fill (the venue cancelled or adjusted it, kill switch 10). Writes a
        row that reverses every amount of the fill, and a settlement correction if its window
        has settled. Returns False if the fill is already busted; UnknownFill if never recorded.
        """
        with self._lock:
            f = self._require(venue_fill_id)
            if venue_fill_id in self._busted:
                return False
            self._commit(self._bust_row(f, reason, local_ts))
            self._sync_payout(f["market_slug"], "bust")
            return True

    def record_correction(self, venue_fill_id: str, reason: str, *, replacement_id: str,
                          **fill: Any) -> bool:
        """Correct a fill: bust it, then record `replacement_id` with the other arguments of
        `record_fill` (corrects points at the original). Idempotent: a step already in the
        ledger is skipped. Returns True if anything was written."""
        if replacement_id == venue_fill_id:
            raise ValueError("the replacement needs its own venue fill id")
        with self._lock:
            f = self._require(venue_fill_id)
            local = fill.pop("local_ts", None)
            local = time.time() if local is None else float(local)
            wrote = False
            slugs = {f["market_slug"]}
            if venue_fill_id not in self._busted:
                self._commit(self._bust_row(f, reason, local))
                wrote = True
            if replacement_id not in self._fills:
                row = self._fill_row(replacement_id, corrects=venue_fill_id, local_ts=local,
                                     **fill)
                self._commit(row)
                slugs.add(row["market_slug"])
                wrote = True
            for slug in slugs:
                self._sync_payout(slug, "correction")
            return wrote

    def record_settlement(self, market_slug: str, outcome: str, *,
                          window_start: float | None = None, window_end: float | None = None,
                          venue_position: Num | None = None,
                          local_ts: float | None = None) -> bool:
        """Record a window's settlement. The payout is the ledger's position in the window,
        paid at 1 per contract if the outcome ("up" or "down") is the held side's. venue_position,
        when given, is compared with the ledger (position_mismatch). Returns True if written,
        False if the window is already settled with the same outcome; LedgerConflict otherwise.
        """
        _nonempty(market_slug, "market_slug")
        if outcome not in OUTCOMES:
            raise ValueError(f"outcome {outcome!r}: expected 'up' or 'down'")
        with self._lock:
            prior = self._settled.get(market_slug)
            if prior is not None:
                if prior["outcome"] != outcome:
                    raise LedgerConflict(f"{market_slug} is settled as {prior['outcome']}")
                return False
            pos = self._position(market_slug)
            payout = _payout(pos, outcome)
            vp = None if venue_position is None else _d(venue_position, "venue_position")
            self._commit({
                "type": "settlement", "market_slug": market_slug, "outcome": outcome,
                "window_start": _f(window_start), "window_end": _f(window_end),
                "position": _s(pos), "venue_position": None if vp is None else _s(vp),
                "position_mismatch": None if vp is None else vp != pos,
                "payout_usd": _s(payout), "cash_usd": _s(payout), "local_ts": _now(local_ts),
            })
            return True

    def record_cash(self, amount_usd: Num, *, kind: str, ref: str,
                    local_ts: float | None = None) -> bool:
        """Record a cash movement. kind "deposit" needs a positive amount, "withdrawal" a
        negative one, "adjustment" any nonzero one. ref is the venue's transfer id; a repeated
        ref is ignored (returns False)."""
        _nonempty(ref, "ref")
        if kind not in CASH_KINDS:
            raise ValueError(f"kind {kind!r}: expected one of {CASH_KINDS}")
        amt = _d(amount_usd, "amount_usd")
        if amt == 0 or (kind == "deposit" and amt < 0) or (kind == "withdrawal" and amt > 0):
            raise ValueError(f"amount {amt} does not fit kind {kind!r} (withdrawals are negative)")
        with self._lock:
            if ref in self._cash_refs:
                return False
            self._commit({"type": "cash", "kind": kind, "ref": ref, "cash_usd": _s(amt),
                          "local_ts": _now(local_ts)})
            return True

    def record_balance(self, balance_usd: Num, *, local_ts: float | None = None,
                       source: str = "venue") -> None:
        """Append a venue balance snapshot. It carries no cash and changes no state."""
        with self._lock:
            self._commit({"type": "balance", "balance_usd": _s(_d(balance_usd, "balance_usd")),
                          "source": source, "local_ts": _now(local_ts)})

    # ---- reads ---------------------------------------------------------------------------

    def rows(self) -> list[dict[str, Any]]:
        """Every row in file order (copies)."""
        with self._lock:
            return [dict(r) for r in self._rows]

    def expected_cash(self) -> Decimal:
        """The cash the account should hold: the sum of every row's cash_usd."""
        with self._lock:
            return sum((Decimal(r["cash_usd"]) for r in self._rows if "cash_usd" in r), ZERO)

    def position(self, slug: str) -> Decimal:
        """Net open contracts in Up terms (long Up positive). Zero once the window settled."""
        with self._lock:
            return ZERO if slug in self._settled else self._position(slug)

    def positions(self) -> dict[str, Decimal]:
        """Nonzero open positions by window."""
        with self._lock:
            open_slugs = [s for s in self._by_slug if s not in self._settled]
            out = {slug: self._position(slug) for slug in open_slugs}
            return {slug: q for slug, q in out.items() if q != 0}

    def reconcile_balance(self, venue_balance: Num, tol: Num = 0.01) -> tuple[bool, Decimal]:
        """Compare the venue's USD balance with expected_cash(). Returns (ok, diff) with
        diff = venue - expected and ok = |diff| <= tol. Reads only; record_balance keeps a
        snapshot. Reconcile after a window's settlement credit (about a minute after close)."""
        with self._lock:
            diff = _d(venue_balance, "venue_balance") - self.expected_cash()
        return abs(diff) <= _d(tol, "tol"), diff

    def trading_day_of(self, ts: float) -> str:
        return export.trading_day(ts, day_start=self.day_start, tz=self.tz)

    def daily_summary(self, date: str) -> dict[str, Any]:
        """Fees, rebates, trade cash and payouts for trading day `date` (YYYY-MM-DD)."""
        with self._lock:
            return export.summary(self._rows, date, self.trading_day_of)

    def daily_csv(self, date: str, out_path: str | Path) -> int:
        """Write trading day `date` to a CSV (columns in ledger.export.COLUMNS). Returns the
        number of rows written."""
        with self._lock:
            lines = export.csv_rows(self._rows, date, self.trading_day_of)
        return export.write_csv(lines, out_path)
