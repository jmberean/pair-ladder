"""Normalize Gamma market records and Data API trades into flat rows.

Everything that could change between markets (fees, tick, min size, oracle config,
rules text) is kept as data so the metadata monitor can diff it.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime


def _json_field(v: object) -> object:
    """Gamma returns some list fields as JSON strings."""
    if isinstance(v, str):
        try:
            return json.loads(v)
        except json.JSONDecodeError:
            return v
    return v


def _canon(v: object) -> str:
    return json.dumps(v, sort_keys=True, separators=(",", ":"))


def _ts(s: str | None) -> int | None:
    if not s:
        return None
    s = s.strip().replace(" ", "T")
    if s.endswith("+00"):
        s += ":00"
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())


@dataclass(frozen=True)
class MarketRecord:
    product: str
    slug: str
    window_start: int
    window_end: int
    condition_id: str
    up_token_id: str
    down_token_id: str
    closed: bool
    resolution_status: str | None
    up_won: bool | None  # None while unresolved
    closed_time: int | None
    tick: float | None
    min_size: float | None
    fee_schedule: str  # canonical JSON
    fee_type: str | None
    crypto_market_config: str  # canonical JSON
    resolution_source: str | None
    description_sha256: str
    fetched_at: int
    raw_json: str

    def row(self) -> dict:
        return asdict(self)


def parse_market(event: dict, *, product: str, window_start: int, tenor_s: int,
                 fetched_at: int) -> MarketRecord:
    markets = event.get("markets") or []
    if len(markets) != 1:
        raise ValueError(f"{event.get('slug')}: expected 1 market, got {len(markets)}")
    m = markets[0]
    outcomes = _json_field(m.get("outcomes"))
    tokens = _json_field(m.get("clobTokenIds"))
    if outcomes != ["Up", "Down"] or not isinstance(tokens, list) or len(tokens) != 2:
        raise ValueError(f"{m.get('slug')}: unexpected outcomes/tokens {outcomes} {tokens}")

    status = m.get("umaResolutionStatus")
    up_won: bool | None = None
    prices = _json_field(m.get("outcomePrices"))
    if m.get("closed") and status == "resolved" and isinstance(prices, list):
        pu, pd = (float(x) for x in prices)
        if (pu, pd) == (1.0, 0.0):
            up_won = True
        elif (pu, pd) == (0.0, 1.0):
            up_won = False
        else:
            raise ValueError(f"{m.get('slug')}: resolved with outcomePrices {prices}")

    event_start = _ts(m.get("eventStartTime"))
    if event_start is not None and event_start != window_start:
        raise ValueError(f"{m.get('slug')}: eventStartTime {event_start} != slug {window_start}")

    return MarketRecord(
        product=product,
        slug=m["slug"],
        window_start=window_start,
        window_end=window_start + tenor_s,
        condition_id=m["conditionId"],
        up_token_id=str(tokens[0]),
        down_token_id=str(tokens[1]),
        closed=bool(m.get("closed")),
        resolution_status=status,
        up_won=up_won,
        closed_time=_ts(m.get("closedTime")),
        tick=_f(m.get("orderPriceMinTickSize")),
        min_size=_f(m.get("orderMinSize")),
        fee_schedule=_canon(m.get("feeSchedule")),
        fee_type=m.get("feeType"),
        crypto_market_config=_canon(m.get("cryptoMarketConfig")),
        resolution_source=m.get("resolutionSource"),
        description_sha256=hashlib.sha256((m.get("description") or "").encode()).hexdigest(),
        fetched_at=fetched_at,
        raw_json=_canon(event),
    )


def _f(v: object) -> float | None:
    return None if v is None else float(v)  # type: ignore[arg-type]


# Only the fields research needs. Display names, bios and avatars are dropped.
TRADE_FIELDS = (
    "transaction_hash", "proxy_wallet", "token_id", "outcome", "outcome_index",
    "side", "price", "size", "timestamp",
)


def trade_rows(trades: list[dict], *, window_start: int, condition_id: str) -> list[dict]:
    rows = []
    for t in trades:
        if t.get("condition_id") != condition_id:
            raise ValueError(f"trade for {t.get('condition_id')} in window {condition_id}")
        r = {k: t.get(k) for k in TRADE_FIELDS}
        r["price"] = float(r["price"])
        r["size"] = float(r["size"])
        r["timestamp"] = int(r["timestamp"])
        r["outcome_index"] = int(r["outcome_index"])
        r["window_start"] = window_start
        rows.append(r)
    return rows
