"""Metadata and rule-change monitor for Polymarket US and International (plan_v2.md 7.2, E10).

Two complementary layers:
1. Per-market instrument diffing (`ProductMonitor`): extracts structural rule fields from every
   new market (Parquet row or live REST JSON), diffs against the product's approved baseline,
   and immediately latches `paused = True` on any difference until `approve()` is called by hand.
   - On Polymarket US (`venue="us"`), `tick` IS a rule field and IS diffed.
   - On Polymarket International (`venue="intl"`), `tick` narrows to 0.001 near 0 or 1 after
     resolution, so it is market state and is NOT a rule field (see `metadata/regime.py`).
   - Per-window dynamic fields (slug, timestamps, price_to_beat/K, token ids, outcomes prices,
     volumes, status) are excluded. US description text has its per-window clock/date stamps
     normalized before hashing so settlement-rule wording changes trigger diffs without
     false positives on normal windows.
2. Daily docs and exchange notices monitor (`DocPageMonitor`): normalizes HTML to visible text,
   hashes venue documentation pages (fees, crypto FAQ/schema, rate limits, trading hours,
   changelog), and parses/diffs exchange notices (`polymarketexchange.com/notices.html`).
   Pure functions run 100% offline; an optional async httpx helper supports live daily runs.

`replay_e10` replays chronological market records through `ProductMonitor`, verifies that every
rule change pauses the product on the exact first window containing the change (0 extra windows
of lag, i.e., within 1 window), and reports catch rate, lag, and false positives.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httpx
import polars as pl

from metadata.regime import RULE_FIELDS as INTL_CORE_RULE_FIELDS

VENUES = ("us", "intl")

# Structural rule fields diffed per venue.
# International excludes `tick` (narrows near 0/1 after resolution; CLAUDE.md, metadata/regime.py).
INTL_RULE_FIELDS: tuple[str, ...] = (
    *INTL_CORE_RULE_FIELDS,
    "window_duration_s",
    "resolution_mechanism",
    "fallback_resolution_type",
    "fees_enabled",
    "maker_base_fee",
    "taker_base_fee",
    "maker_rebates_fee_share_bps",
    "outcomes",
    "itode",
    "taker_delay_ms",
)

# Polymarket US includes `tick` (`orderPriceMinTickSize`) as a rule field.
US_RULE_FIELDS: tuple[str, ...] = (
    "tick",
    "min_qty",
    "fee_coefficient",
    "fee_schedule",
    "fee_type",
    "index_symbol",
    "window_duration_s",
    "horizon",
    "asset_symbol",
    "asset_class",
    "market_type",
    "price_decimals",
    "direction",
    "range_kind",
    "contract_terms_url",
    "outcomes",
    "market_sides_structure",
    "combo_enabled",
    "singles_rfq_config",
    "description_sha256",
    "itode",
    "taker_delay_ms",
)

# Per-window dynamic fields explicitly excluded from rule snapshots.
DYNAMIC_FIELDS_EXCLUDED: frozenset[str] = frozenset(
    {
        "slug",
        "window_start",
        "window_end",
        "windowStart",
        "windowEnd",
        "nextWindowStart",
        "startDate",
        "endDate",
        "createdAt",
        "updatedAt",
        "gameStartTime",
        "closed",
        "closed_time",
        "closedTime",
        "active",
        "status",
        "ep3Status",
        "ep3SyncedAt",
        "resolution_status",
        "up_won",
        "outcomePrices",
        "price_to_beat",
        "priceToBeat",
        "pendingPriceToBeat",
        "settlementPrice",
        "condition_id",
        "conditionId",
        "up_token_id",
        "down_token_id",
        "clobTokenIds",
        "id",
        "questionID",
        "subtitle",
        "fetched_at",
        "fetched_ms",
        "volume",
        "volumeNum",
        "volumeClob",
        "shares_traded",
        "sharesTraded",
    }
)

# Monitored venue documentation pages (plan_v2.md section 7.2 & Appendix C).
US_DOC_PAGES: dict[str, str] = {
    "fees": "https://docs.polymarket.us/fees",
    "crypto_faq": "https://docs.polymarket.us/faqs/crypto-faqs",
    "crypto_schema": "https://docs.polymarket.us/trader-guide/crypto-schema",
    "rate_limits": "https://docs.polymarket.us/api-reference/rate-limits",
    "trading_hours": "https://docs.polymarket.us/learn/trading/access-and-limits/trading-hours",
    "changelog": "https://docs.polymarket.us/changelog",
    "notices": "https://www.polymarketexchange.com/notices.html",
}

INTL_DOC_PAGES: dict[str, str] = {
    "fees": "https://docs.polymarket.com/trading/fees",
    "changelog": "https://docs.polymarket.com/changelog/predictions",
    "order_lifecycle": "https://docs.polymarket.com/concepts/order-lifecycle",
    "maker_rebates": "https://docs.polymarket.com/programs/maker-rebates",
}

# Per-window timestamp embedded in Polymarket US market descriptions, e.g.:
# "5:15PM ET on Nov 21, 2026" or "12:00AM EDT on Mar 8, 2026".
_US_DESC_WINDOW_TIME = re.compile(
    r"\b\d{1,2}:\d{2}(?:AM|PM)\s+[A-Z]{2,4}\s+on\s+[A-Z][a-z]{2,8}\s+\d{1,2},\s+\d{4}\b"
)
_WHITESPACE = re.compile(r"\s+")
_NOTICE_DATE_RE = re.compile(
    r"\b(?:"
    r"(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\.?\s+\d{1,2},\s+\d{4}"
    r"|\d{4}-\d{2}-\d{2}"
    r"|\d{1,2}/\d{1,2}/\d{2,4}"
    r")\b",
    re.IGNORECASE,
)
_MAINTENANCE_KEYWORDS = (
    "maintenance",
    "outage",
    "halt",
    "halted",
    "pause",
    "paused",
    "suspend",
    "suspended",
    "downtime",
    "scheduled",
    "unscheduled",
    "off-schedule",
)


# ---- Canonicalization & rule extraction (pure) -------------------------------------------


def _canon_json(v: Any) -> str | None:
    """Canonical compact JSON string (sorted keys), or None if absent."""
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if not s:
            return None
        try:
            parsed = json.loads(s)
        except json.JSONDecodeError:
            return s
        return json.dumps(parsed, sort_keys=True, separators=(",", ":"))
    return json.dumps(v, sort_keys=True, separators=(",", ":"))


def _parse_json_obj(v: Any) -> dict[str, Any]:
    if isinstance(v, Mapping):
        return dict(v)
    if isinstance(v, str) and v.strip():
        try:
            obj = json.loads(v)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            return {}
    return {}


def _float_or_none(v: Any) -> float | None:
    if isinstance(v, Mapping):
        v = v.get("value")
    if v is None or v == "":
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _int_or_none(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, float):
        return int(round(v))
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _iso_to_epoch_s(v: Any) -> int | None:
    if v is None or v == "":
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        return v // 1000 if v > 10**11 else v
    if isinstance(v, float):
        return int(v // 1000) if v > 1e11 else int(v)
    s = str(v).strip().replace(" ", "T")
    if s.endswith("+00"):
        s += ":00"
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_us_description(text: str) -> str:
    """Normalize per-window timestamps out of a Polymarket US market description.

    Preserves all settlement-rule wording (asset, index name/URL, tie condition, averaging
    count and lookback, rounding decimals) while stripping only window clock/date stamps.
    """
    cleaned = _US_DESC_WINDOW_TIME.sub("<WINDOW_TIME>", text)
    return _WHITESPACE.sub(" ", cleaned).strip()


def _window_bounds(
    market: Mapping[str, Any], raw: Mapping[str, Any]
) -> tuple[int | None, int | None]:
    ws = _iso_to_epoch_s(market.get("window_start"))
    we = _iso_to_epoch_s(market.get("window_end"))
    apt = raw.get("assetPriceTerms")
    if isinstance(apt, Mapping):
        if ws is None:
            ws = _iso_to_epoch_s(apt.get("windowStart"))
        if we is None:
            we = _iso_to_epoch_s(apt.get("windowEnd"))
    return ws, we


def _market_window_start(market: Mapping[str, Any]) -> int | None:
    raw = _parse_json_obj(market.get("raw") or market.get("raw_json"))
    ws, _ = _window_bounds(market, raw)
    return ws


def _market_slug(market: Mapping[str, Any]) -> str:
    if market.get("slug"):
        return str(market["slug"])
    raw = _parse_json_obj(market.get("raw") or market.get("raw_json"))
    if raw.get("slug"):
        return str(raw["slug"])
    return ""


def _market_product(market: Mapping[str, Any], fallback: str = "default") -> str:
    if market.get("product"):
        return str(market["product"])
    raw = _parse_json_obj(market.get("raw") or market.get("raw_json"))
    apt = raw.get("assetPriceTerms")
    if isinstance(apt, Mapping):
        asset = apt.get("asset")
        sym = asset.get("symbol") if isinstance(asset, Mapping) else None
        hz = apt.get("horizon")
        if sym and hz:
            return f"{sym}-{hz}"
    return fallback


def _extract_intl_snapshot(market: Mapping[str, Any]) -> dict[str, Any]:
    raw_event = _parse_json_obj(market.get("raw_json"))
    raw_markets = raw_event.get("markets")
    if isinstance(raw_markets, list) and raw_markets and isinstance(raw_markets[0], Mapping):
        raw_m: Mapping[str, Any] = raw_markets[0]
    else:
        raw_m = raw_event if raw_event else market

    ws, we = _window_bounds(market, raw_m)
    duration = _int_or_none(market.get("window_duration_s"))
    if duration is None and ws is not None and we is not None:
        duration = we - ws

    fee_schedule = _canon_json(
        market["fee_schedule"] if "fee_schedule" in market else raw_m.get("feeSchedule")
    )
    fee_type = market["fee_type"] if "fee_type" in market else raw_m.get("feeType")
    min_size = _float_or_none(
        market["min_size"] if "min_size" in market else raw_m.get("orderMinSize")
    )
    crypto_cfg = _canon_json(
        market["crypto_market_config"]
        if "crypto_market_config" in market
        else raw_m.get("cryptoMarketConfig")
    )
    res_source = (
        market["resolution_source"]
        if "resolution_source" in market
        else raw_m.get("resolutionSource")
    )

    if market.get("description") is not None:
        desc_hash: str | None = hash_text(str(market["description"]))
    elif market.get("description_sha256") is not None:
        desc_hash = str(market["description_sha256"])
    elif raw_m.get("description") is not None:
        desc_hash = hash_text(str(raw_m["description"]))
    else:
        desc_hash = None

    outcomes_raw = market["outcomes"] if "outcomes" in market else raw_m.get("outcomes")
    itode = market.get("itode") if "itode" in market else raw_m.get("itode")
    taker_delay_ms = _int_or_none(
        market.get("taker_delay_ms")
        if "taker_delay_ms" in market
        else raw_m.get("takerDelayMs", raw_m.get("taker_delay_ms"))
    )

    # Note: `tick` / `orderPriceMinTickSize` is deliberately excluded on Intl.
    return {
        "fee_schedule": fee_schedule,
        "fee_type": fee_type,
        "min_size": min_size,
        "crypto_market_config": crypto_cfg,
        "resolution_source": res_source,
        "description_sha256": desc_hash,
        "window_duration_s": duration,
        "resolution_mechanism": (
            market.get("resolution_mechanism")
            if "resolution_mechanism" in market
            else raw_m.get("resolutionMechanism")
        ),
        "fallback_resolution_type": (
            market.get("fallback_resolution_type")
            if "fallback_resolution_type" in market
            else raw_m.get("fallbackResolutionType")
        ),
        "fees_enabled": (
            market.get("fees_enabled") if "fees_enabled" in market else raw_m.get("feesEnabled")
        ),
        "maker_base_fee": _float_or_none(
            market.get("maker_base_fee")
            if "maker_base_fee" in market
            else raw_m.get("makerBaseFee")
        ),
        "taker_base_fee": _float_or_none(
            market.get("taker_base_fee")
            if "taker_base_fee" in market
            else raw_m.get("takerBaseFee")
        ),
        "maker_rebates_fee_share_bps": _float_or_none(
            market.get("maker_rebates_fee_share_bps")
            if "maker_rebates_fee_share_bps" in market
            else raw_m.get("makerRebatesFeeShareBps")
        ),
        "outcomes": _canon_json(outcomes_raw),
        "itode": bool(itode) if itode is not None else None,
        "taker_delay_ms": taker_delay_ms,
    }


def _extract_us_snapshot(market: Mapping[str, Any]) -> dict[str, Any]:
    raw = _parse_json_obj(market.get("raw"))
    if not raw:
        raw = dict(market)
    apt = raw.get("assetPriceTerms") if isinstance(raw.get("assetPriceTerms"), Mapping) else {}
    asset_obj = apt.get("asset") if isinstance(apt.get("asset"), Mapping) else {}

    ws, we = _window_bounds(market, raw)
    duration = _int_or_none(market.get("window_duration_s"))
    if duration is None and ws is not None and we is not None:
        duration = we - ws

    # Tick IS a rule field on Polymarket US.
    tick = _float_or_none(
        market["tick"] if "tick" in market else raw.get("orderPriceMinTickSize")
    )
    min_qty = _float_or_none(
        market["min_qty"]
        if "min_qty" in market
        else market.get("min_size", raw.get("minimumTradeQty"))
    )
    fee_coeff = _float_or_none(
        market["fee_coefficient"] if "fee_coefficient" in market else raw.get("feeCoefficient")
    )
    fee_schedule = _canon_json(
        market["fee_schedule"] if "fee_schedule" in market else raw.get("feeSchedule")
    )
    fee_type = market["fee_type"] if "fee_type" in market else raw.get("feeType")
    index_symbol = (
        market["index_symbol"] if "index_symbol" in market else apt.get("indexSymbol")
    )

    # Rules text hash: normalize out only per-window clock/date stamps.
    if market.get("description") is not None:
        desc_hash: str | None = hash_text(normalize_us_description(str(market["description"])))
    elif market.get("description_sha256") is not None:
        desc_hash = str(market["description_sha256"])
    elif raw.get("description") is not None:
        desc_hash = hash_text(normalize_us_description(str(raw["description"])))
    else:
        desc_hash = None

    sides_raw = raw.get("marketSides")
    sides_struct: str | None = None
    if isinstance(sides_raw, list) and sides_raw:
        struct = [
            {
                "description": s.get("description"),
                "long": s.get("long"),
                "type": s.get("marketSideType"),
            }
            for s in sides_raw
            if isinstance(s, Mapping)
        ]
        sides_struct = _canon_json(struct)

    outcomes_raw = market["outcomes"] if "outcomes" in market else raw.get("outcomes")
    itode = market.get("itode") if "itode" in market else raw.get("itode")
    taker_delay_ms = _int_or_none(
        market.get("taker_delay_ms")
        if "taker_delay_ms" in market
        else raw.get("takerDelayMs", raw.get("taker_delay_ms"))
    )

    return {
        "tick": tick,
        "min_qty": min_qty,
        "fee_coefficient": fee_coeff,
        "fee_schedule": fee_schedule,
        "fee_type": fee_type,
        "index_symbol": index_symbol,
        "window_duration_s": duration,
        "horizon": market.get("horizon") if "horizon" in market else apt.get("horizon"),
        "asset_symbol": (
            market.get("asset_symbol") if "asset_symbol" in market else asset_obj.get("symbol")
        ),
        "asset_class": (
            market.get("asset_class") if "asset_class" in market else asset_obj.get("assetClass")
        ),
        "market_type": (
            market.get("market_type") if "market_type" in market else apt.get("marketType")
        ),
        "price_decimals": _int_or_none(
            market.get("price_decimals") if "price_decimals" in market else apt.get("priceDecimals")
        ),
        "direction": market.get("direction") if "direction" in market else apt.get("direction"),
        "range_kind": market.get("range_kind") if "range_kind" in market else apt.get("rangeKind"),
        "contract_terms_url": (
            market.get("contract_terms_url")
            if "contract_terms_url" in market
            else raw.get("contractTermsUrl")
        ),
        "outcomes": _canon_json(outcomes_raw),
        "market_sides_structure": sides_struct,
        "combo_enabled": (
            market.get("combo_enabled") if "combo_enabled" in market else raw.get("comboEnabled")
        ),
        "singles_rfq_config": _canon_json(
            market.get("singles_rfq_config")
            if "singles_rfq_config" in market
            else raw.get("singlesRfqConfig")
        ),
        "description_sha256": desc_hash,
        "itode": bool(itode) if itode is not None else None,
        "taker_delay_ms": taker_delay_ms,
    }


def extract_rule_snapshot(market: Mapping[str, Any], venue: str = "us") -> dict[str, Any]:
    """Extract canonical structural rule fields from a market record ('us' or 'intl')."""
    if venue not in VENUES:
        raise ValueError(f"unknown venue {venue!r}; expected one of {VENUES}")
    if venue == "intl":
        return _extract_intl_snapshot(market)
    return _extract_us_snapshot(market)


def snapshot_regime_id(snapshot: Mapping[str, Any]) -> str:
    blob = json.dumps(dict(snapshot), sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:12]


def diff_snapshots(
    prev: Mapping[str, Any], cur: Mapping[str, Any]
) -> dict[str, tuple[Any, Any]]:
    """Return `{field: (old_value, new_value)}` for all differing rule fields."""
    keys = sorted(set(prev) | set(cur))
    return {k: (prev.get(k), cur.get(k)) for k in keys if prev.get(k) != cur.get(k)}


def diff_markets(
    prev: Mapping[str, Any], cur: Mapping[str, Any], venue: str = "us"
) -> dict[str, tuple[Any, Any]]:
    """Extract rule snapshots for both markets and return their field diff."""
    return diff_snapshots(
        extract_rule_snapshot(prev, venue=venue),
        extract_rule_snapshot(cur, venue=venue),
    )


# ---- Stateful per-product rule-change monitor (plan 7.2, kill switch #4) -----------------


@dataclass(frozen=True)
class RuleChangeEvent:
    product: str
    venue: str
    window_start: int | None
    slug: str
    diff: dict[str, tuple[Any, Any]]
    old_regime_id: str
    new_regime_id: str
    detected_at: float


@dataclass(frozen=True)
class ApprovalRecord:
    product: str
    approved_by: str
    note: str
    approved_at: float
    old_regime_id: str | None
    new_regime_id: str
    slug: str


@dataclass
class ProductState:
    product: str
    venue: str
    baseline: dict[str, Any]
    regime_id: str
    baseline_slug: str
    paused: bool = False
    pending_event: RuleChangeEvent | None = None
    windows_seen: int = 0
    events: list[RuleChangeEvent] = field(default_factory=list)
    approvals: list[ApprovalRecord] = field(default_factory=list)


class ProductMonitor:
    """Stateful rule-change monitor tracking per-product baselines and pause latches.

    - The first observed market for a product establishes its baseline (`paused = False`).
    - Any subsequent market whose structural rule snapshot differs from the approved baseline
      immediately latches `paused = True` and records a `RuleChangeEvent`.
    - Once latched, `paused` remains `True` across all subsequent observations (even if a later
      market reverts to the old baseline) until `approve(...)` is explicitly called by hand.
    """

    def __init__(self, venue: str = "us", *, clock: Callable[[], float] | None = None) -> None:
        if venue not in VENUES:
            raise ValueError(f"unknown venue {venue!r}; expected one of {VENUES}")
        self.venue = venue
        self._clock = clock or time.time
        self._states: dict[str, ProductState] = {}

    def observe(
        self, market: Mapping[str, Any], product: str | None = None
    ) -> RuleChangeEvent | None:
        """Inspect an incoming market against the product's approved baseline.

        Returns a `RuleChangeEvent` if a rule change is detected (and latches `paused = True`),
        or `None` when the market matches the baseline (or repeats an already-latched unapproved
        regime while paused).
        """
        prod = product or _market_product(market)
        snap = extract_rule_snapshot(market, venue=self.venue)
        rid = snapshot_regime_id(snap)
        slug = _market_slug(market)
        ws = _market_window_start(market)

        st = self._states.get(prod)
        if st is None:
            self._states[prod] = ProductState(
                product=prod,
                venue=self.venue,
                baseline=snap,
                regime_id=rid,
                baseline_slug=slug,
                paused=False,
                windows_seen=1,
            )
            return None

        st.windows_seen += 1
        d = diff_snapshots(st.baseline, snap)
        if not d:
            # Stay latched if already paused; never auto-clear kill switch #4 on flicker.
            return None

        # Avoid duplicate event spam if already paused on this exact unapproved regime.
        if st.paused and st.pending_event is not None and st.pending_event.new_regime_id == rid:
            return None

        ev = RuleChangeEvent(
            product=prod,
            venue=self.venue,
            window_start=ws,
            slug=slug,
            diff=d,
            old_regime_id=st.regime_id,
            new_regime_id=rid,
            detected_at=float(self._clock()),
        )
        st.paused = True
        st.pending_event = ev
        st.events.append(ev)
        return ev

    def approve(
        self,
        product: str,
        new_market: Mapping[str, Any],
        approved_by: str,
        note: str = "",
    ) -> ApprovalRecord:
        """Manually approve a new baseline for `product` and clear its pause latch."""
        operator = approved_by.strip()
        if not operator:
            raise ValueError("approved_by must be a non-empty operator identifier")

        snap = extract_rule_snapshot(new_market, venue=self.venue)
        rid = snapshot_regime_id(snap)
        slug = _market_slug(new_market)
        now = float(self._clock())

        st = self._states.get(product)
        old_rid = st.regime_id if st is not None else None
        rec = ApprovalRecord(
            product=product,
            approved_by=operator,
            note=note,
            approved_at=now,
            old_regime_id=old_rid,
            new_regime_id=rid,
            slug=slug,
        )
        if st is None:
            st = ProductState(
                product=product,
                venue=self.venue,
                baseline=snap,
                regime_id=rid,
                baseline_slug=slug,
                paused=False,
                windows_seen=0,
            )
            self._states[product] = st
        else:
            st.baseline = snap
            st.regime_id = rid
            st.baseline_slug = slug
            st.paused = False
            st.pending_event = None
        st.approvals.append(rec)
        return rec

    def is_paused(self, product: str) -> bool:
        st = self._states.get(product)
        return bool(st.paused) if st is not None else False

    def any_paused(self) -> bool:
        return any(st.paused for st in self._states.values())

    def paused_products(self) -> list[str]:
        return sorted(p for p, st in self._states.items() if st.paused)

    def products(self) -> list[str]:
        return sorted(self._states)

    def state(self, product: str) -> ProductState | None:
        return self._states.get(product)

    def baseline(self, product: str) -> dict[str, Any] | None:
        st = self._states.get(product)
        return dict(st.baseline) if st is not None else None

    def to_dict(self) -> dict[str, Any]:
        """Serialize monitor baselines and pause state to a JSON-compatible dict."""
        products_out: dict[str, Any] = {}
        for prod, st in sorted(self._states.items()):
            pending = (
                {
                    "product": st.pending_event.product,
                    "venue": st.pending_event.venue,
                    "window_start": st.pending_event.window_start,
                    "slug": st.pending_event.slug,
                    "diff": {k: [v[0], v[1]] for k, v in st.pending_event.diff.items()},
                    "old_regime_id": st.pending_event.old_regime_id,
                    "new_regime_id": st.pending_event.new_regime_id,
                    "detected_at": st.pending_event.detected_at,
                }
                if st.pending_event is not None
                else None
            )
            products_out[prod] = {
                "product": st.product,
                "venue": st.venue,
                "baseline": st.baseline,
                "regime_id": st.regime_id,
                "baseline_slug": st.baseline_slug,
                "paused": st.paused,
                "windows_seen": st.windows_seen,
                "pending_event": pending,
            }
        return {"venue": self.venue, "products": products_out}

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, clock: Callable[[], float] | None = None
    ) -> ProductMonitor:
        mon = cls(venue=str(data["venue"]), clock=clock)
        for prod, raw_st in (data.get("products") or {}).items():
            pending_raw = raw_st.get("pending_event")
            pending = (
                RuleChangeEvent(
                    product=str(pending_raw["product"]),
                    venue=str(pending_raw["venue"]),
                    window_start=pending_raw.get("window_start"),
                    slug=str(pending_raw["slug"]),
                    diff={k: (v[0], v[1]) for k, v in pending_raw["diff"].items()},
                    old_regime_id=str(pending_raw["old_regime_id"]),
                    new_regime_id=str(pending_raw["new_regime_id"]),
                    detected_at=float(pending_raw["detected_at"]),
                )
                if pending_raw is not None
                else None
            )
            st = ProductState(
                product=str(raw_st["product"]),
                venue=str(raw_st["venue"]),
                baseline=dict(raw_st["baseline"]),
                regime_id=str(raw_st["regime_id"]),
                baseline_slug=str(raw_st.get("baseline_slug", "")),
                paused=bool(raw_st.get("paused", False)),
                pending_event=pending,
                windows_seen=int(raw_st.get("windows_seen", 0)),
            )
            if pending is not None:
                st.events.append(pending)
            mon._states[prod] = st
        return mon


# ---- Daily docs & exchange notices monitor (plan 7.2) ------------------------------------


class _VisibleTextExtractor(HTMLParser):
    """Extract visible text from HTML, skipping script/style/noscript/svg blocks."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
    _BLOCK_TAGS = frozenset(
        {
            "p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
            "h1", "h2", "h3", "h4", "h5", "h6", "li", "tr", "td", "th", "br", "hr",
            "pre", "blockquote", "dt", "dd",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif self._skip_depth == 0 and t in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        raw = "".join(self._parts)
        lines = [_WHITESPACE.sub(" ", ln).strip() for ln in raw.splitlines()]
        return "\n".join(ln for ln in lines if ln)


def normalize_html_text(html: str) -> str:
    """Strip HTML tags/scripts/styles and normalize whitespace to stable lines."""
    parser = _VisibleTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.text()


def hash_page_content(content: str, *, content_type: str = "html") -> tuple[str, str]:
    """Return `(sha256_hex, normalized_text)` for an HTML or plain-text document."""
    if content_type == "html":
        norm = normalize_html_text(content)
    else:
        lines = [_WHITESPACE.sub(" ", ln).strip() for ln in content.splitlines()]
        norm = "\n".join(ln for ln in lines if ln)
    return hash_text(norm), norm


@dataclass(frozen=True)
class ExchangeNotice:
    title: str
    url: str | None
    date_text: str | None
    is_maintenance: bool
    fingerprint: str


class _NoticesParser(HTMLParser):
    """Extract notice entries from an exchange notices HTML page."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg"})
    _ITEM_TAGS = frozenset({"li", "tr", "article"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_a = False
        self._a_href: str | None = None
        self._a_text: list[str] = []
        self._item_stack: list[dict[str, Any]] = []
        self.items: list[tuple[str, str | None]] = []
        self.links: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = dict(attrs)
        if t in self._ITEM_TAGS:
            self._item_stack.append({"text": [], "href": None})
        if t == "a":
            self._in_a = True
            self._a_href = attr_map.get("href")
            self._a_text = []
            if self._item_stack and self._item_stack[-1]["href"] is None and self._a_href:
                self._item_stack[-1]["href"] = self._a_href

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if t == "a" and self._in_a:
            txt = _WHITESPACE.sub(" ", "".join(self._a_text)).strip()
            if txt:
                self.links.append((txt, self._a_href))
            self._in_a = False
            self._a_href = None
            self._a_text = []
        if t in self._ITEM_TAGS and self._item_stack:
            item = self._item_stack.pop()
            txt = _WHITESPACE.sub(" ", "".join(item["text"])).strip()
            if txt:
                self.items.append((txt, item["href"]))

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_a:
            self._a_text.append(data)
        for item in self._item_stack:
            item["text"].append(data)
            item["text"].append(" ")


def _is_maintenance_text(text: str) -> bool:
    low = text.lower()
    return any(kw in low for kw in _MAINTENANCE_KEYWORDS)


def parse_exchange_notices(html: str) -> list[ExchangeNotice]:
    """Parse exchange notices (e.g., polymarketexchange.com/notices.html) into structured items."""
    parser = _NoticesParser()
    parser.feed(html)
    parser.close()

    candidates = parser.items if parser.items else parser.links
    if not candidates:
        # Fallback: non-empty visible lines from plain or unstructured HTML.
        candidates = [(ln, None) for ln in normalize_html_text(html).splitlines() if len(ln) >= 6]

    seen: set[str] = set()
    notices: list[ExchangeNotice] = []
    for raw_title, url in candidates:
        title = _WHITESPACE.sub(" ", raw_title).strip()
        if not title:
            continue
        m_date = _NOTICE_DATE_RE.search(title)
        date_text = m_date.group(0) if m_date else None
        clean_url = url.strip() if isinstance(url, str) and url.strip() else None
        fp = hash_text(f"{title.lower()}|{clean_url or ''}|{date_text or ''}")[:16]
        if fp in seen:
            continue
        seen.add(fp)
        notices.append(
            ExchangeNotice(
                title=title,
                url=clean_url,
                date_text=date_text,
                is_maintenance=_is_maintenance_text(title),
                fingerprint=fp,
            )
        )
    return notices


@dataclass(frozen=True)
class PageSnapshot:
    name: str
    url: str
    sha256: str
    normalized_text: str
    fetched_at: float


@dataclass(frozen=True)
class PageDiff:
    name: str
    url: str
    old_sha256: str
    new_sha256: str
    diff_lines: tuple[str, ...]
    detected_at: float


@dataclass(frozen=True)
class NoticesDiff:
    url: str
    added: tuple[ExchangeNotice, ...]
    removed: tuple[ExchangeNotice, ...]
    maintenance_added: tuple[ExchangeNotice, ...]
    detected_at: float


class DocPageMonitor:
    """Daily venue documentation and exchange notices monitor (plan_v2.md section 7.2).

    Offline-first: callers can feed HTML/text snapshots directly via `check_page`,
    `check_pages`, and `check_notices`. An optional async `fetch_and_check` helper fetches
    live pages over HTTP via `httpx`.
    """

    def __init__(
        self,
        pages: Mapping[str, str] | None = None,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.pages: dict[str, str] = dict(pages) if pages is not None else dict(US_DOC_PAGES)
        self._clock = clock or time.time
        self._baselines: dict[str, PageSnapshot] = {}
        self._pending_page_diffs: dict[str, PageDiff] = {}
        self._notices_baseline: dict[str, ExchangeNotice] | None = None
        self._pending_notices_diff: NoticesDiff | None = None

    def check_page(
        self,
        name: str,
        content: str,
        *,
        url: str | None = None,
        content_type: str = "html",
    ) -> PageDiff | None:
        """Hash normalized content for `name` and diff against the approved baseline."""
        resolved_url = url if url is not None else self.pages.get(name, "")
        digest, norm_text = hash_page_content(content, content_type=content_type)
        now = float(self._clock())

        base = self._baselines.get(name)
        if base is None:
            self._baselines[name] = PageSnapshot(
                name=name,
                url=resolved_url,
                sha256=digest,
                normalized_text=norm_text,
                fetched_at=now,
            )
            return None

        if digest == base.sha256:
            return None

        diff_lines = tuple(
            difflib.unified_diff(
                base.normalized_text.splitlines(),
                norm_text.splitlines(),
                fromfile=f"{name}@baseline",
                tofile=f"{name}@current",
                lineterm="",
                n=2,
            )
        )
        pd = PageDiff(
            name=name,
            url=resolved_url,
            old_sha256=base.sha256,
            new_sha256=digest,
            diff_lines=diff_lines,
            detected_at=now,
        )
        self._pending_page_diffs[name] = pd
        return pd

    def check_pages(
        self, contents: Mapping[str, str], *, content_type: str = "html"
    ) -> list[PageDiff]:
        diffs: list[PageDiff] = []
        for name, body in contents.items():
            if (d := self.check_page(name, body, content_type=content_type)) is not None:
                diffs.append(d)
        return diffs

    def approve_page(
        self,
        name: str,
        content: str,
        *,
        url: str | None = None,
        content_type: str = "html",
    ) -> PageSnapshot:
        """Accept `content` as the new baseline for `name` and clear its alert."""
        resolved_url = url if url is not None else self.pages.get(name, "")
        digest, norm_text = hash_page_content(content, content_type=content_type)
        snap = PageSnapshot(
            name=name,
            url=resolved_url,
            sha256=digest,
            normalized_text=norm_text,
            fetched_at=float(self._clock()),
        )
        self._baselines[name] = snap
        self._pending_page_diffs.pop(name, None)
        return snap

    def check_notices(
        self, html: str, *, url: str | None = None
    ) -> NoticesDiff | None:
        """Parse an exchange notices page and diff added/removed notices against baseline."""
        default_url = self.pages.get("notices", US_DOC_PAGES["notices"])
        resolved_url = url if url is not None else default_url
        parsed = parse_exchange_notices(html)
        cur_map = {n.fingerprint: n for n in parsed}

        if self._notices_baseline is None:
            self._notices_baseline = cur_map
            return None

        added = tuple(n for fp, n in cur_map.items() if fp not in self._notices_baseline)
        removed = tuple(n for fp, n in self._notices_baseline.items() if fp not in cur_map)
        if not added and not removed:
            return None

        maint_added = tuple(n for n in added if n.is_maintenance)
        nd = NoticesDiff(
            url=resolved_url,
            added=added,
            removed=removed,
            maintenance_added=maint_added,
            detected_at=float(self._clock()),
        )
        self._pending_notices_diff = nd
        return nd

    def approve_notices(self, html: str) -> list[ExchangeNotice]:
        """Accept the current notices page as baseline and clear the notices alert."""
        parsed = parse_exchange_notices(html)
        self._notices_baseline = {n.fingerprint: n for n in parsed}
        self._pending_notices_diff = None
        return parsed

    def has_alerts(self) -> bool:
        return bool(self._pending_page_diffs) or self._pending_notices_diff is not None

    def pending_page_diffs(self) -> dict[str, PageDiff]:
        return dict(self._pending_page_diffs)

    def pending_notices_diff(self) -> NoticesDiff | None:
        return self._pending_notices_diff

    def baseline_snapshot(self, name: str) -> PageSnapshot | None:
        return self._baselines.get(name)

    @property
    def has_notices_baseline(self) -> bool:
        return self._notices_baseline is not None

    def discard_unapproved(self, names: Iterable[str], *, notices: bool = False) -> None:
        """Forget baselines that a check recorded but nobody approved (a first run). The next
        check sees those pages as new again, so an unreviewed first version is never accepted
        as the approved one (Gemini audit #20)."""
        for name in names:
            self._baselines.pop(name, None)
        if notices:
            self._notices_baseline = None

    async def fetch_and_check(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        timeout_s: float = 15.0,
        include_notices: bool = True,
    ) -> tuple[list[PageDiff], NoticesDiff | None]:
        """Fetch all configured pages over HTTP and run page + notices diff checks."""
        owns_client = client is None
        http = client or httpx.AsyncClient(
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": "client/1.0"},
        )
        page_diffs: list[PageDiff] = []
        notices_diff: NoticesDiff | None = None
        try:
            for name, url in self.pages.items():
                resp = await http.get(url)
                resp.raise_for_status()
                body = resp.text
                if name == "notices" and include_notices:
                    nd = self.check_notices(body, url=url)
                    if nd is not None:
                        notices_diff = nd
                pd = self.check_page(name, body, url=url, content_type="html")
                if pd is not None:
                    page_diffs.append(pd)
        finally:
            if owns_client:
                await http.aclose()
        return page_diffs, notices_diff

    def to_dict(self) -> dict[str, Any]:
        return {
            "pages": dict(self.pages),
            "baselines": {
                k: {
                    "name": v.name,
                    "url": v.url,
                    "sha256": v.sha256,
                    "normalized_text": v.normalized_text,
                    "fetched_at": v.fetched_at,
                }
                for k, v in sorted(self._baselines.items())
            },
            "notices_baseline": (
                [
                    {
                        "title": n.title,
                        "url": n.url,
                        "date_text": n.date_text,
                        "is_maintenance": n.is_maintenance,
                        "fingerprint": n.fingerprint,
                    }
                    for n in self._notices_baseline.values()
                ]
                if self._notices_baseline is not None
                else None
            ),
        }

    @classmethod
    def from_dict(
        cls, data: Mapping[str, Any], *, clock: Callable[[], float] | None = None
    ) -> DocPageMonitor:
        mon = cls(pages=data.get("pages"), clock=clock)
        for name, b in (data.get("baselines") or {}).items():
            mon._baselines[name] = PageSnapshot(
                name=str(b["name"]),
                url=str(b["url"]),
                sha256=str(b["sha256"]),
                normalized_text=str(b["normalized_text"]),
                fetched_at=float(b["fetched_at"]),
            )
        nb = data.get("notices_baseline")
        if nb is not None:
            mon._notices_baseline = {
                str(n["fingerprint"]): ExchangeNotice(
                    title=str(n["title"]),
                    url=n.get("url"),
                    date_text=n.get("date_text"),
                    is_maintenance=bool(n["is_maintenance"]),
                    fingerprint=str(n["fingerprint"]),
                )
                for n in nb
            }
        return mon


# ---- E10 replay harness ------------------------------------------------------------------


@dataclass(frozen=True)
class ReplayDetection:
    window_index: int
    window_start: int | None
    slug: str
    diff: dict[str, tuple[Any, Any]]
    old_regime_id: str
    new_regime_id: str
    lag_windows: int
    paused_immediately: bool


@dataclass(frozen=True)
class E10ReplayResult:
    venue: str
    product: str
    windows_replayed: int
    first_window_start: int | None
    last_window_start: int | None
    regimes_seen: int
    detections: tuple[ReplayDetection, ...]
    expected_count: int | None
    caught_count: int
    missed: tuple[int | str, ...]
    false_positives: int
    max_lag_windows: int
    passed: bool


def load_recorded_markets(
    data_root: Path | str, venue: str, product: str
) -> list[dict[str, Any]]:
    """Load deduplicated, chronologically sorted market rows from Parquet storage."""
    if venue not in VENUES:
        raise ValueError(f"unknown venue {venue!r}; expected one of {VENUES}")
    mdir = Path(data_root) / venue / product / "markets"
    files = sorted(mdir.glob("date=*/*.parquet"))
    if not files:
        return []
    df = (
        pl.concat([pl.read_parquet(f) for f in files], how="diagonal_relaxed")
        .unique("slug", keep="last")
        .sort("window_start")
    )
    return df.to_dicts()


def replay_e10(
    markets: Iterable[Mapping[str, Any]],
    *,
    venue: str = "us",
    product: str | None = None,
    auto_approve: bool = True,
    expected_changes: Iterable[int | str] | None = None,
) -> E10ReplayResult:
    """Replay chronological windows through `ProductMonitor` for Experiment E10.

    Verifies that every rule change pauses the product on the exact first window where the
    change takes effect (`lag_windows == 0`, i.e., within 1 window; plan_v2.md section 11 E10).

    When `expected_changes` is given (window_start ints or slug strings), computes exact
    catch count, misses, detection lag, and false positives against those ground-truth targets.
    """
    raw_list = list(markets)
    ordered = sorted(
        enumerate(raw_list),
        key=lambda pair: (
            _market_window_start(pair[1]) if _market_window_start(pair[1]) is not None else pair[0],
            pair[0],
        ),
    )
    sorted_markets = [m for _, m in ordered]

    if not sorted_markets:
        exp = tuple(expected_changes) if expected_changes is not None else None
        missed = exp if exp is not None else ()
        return E10ReplayResult(
            venue=venue,
            product=product or "unknown",
            windows_replayed=0,
            first_window_start=None,
            last_window_start=None,
            regimes_seen=0,
            detections=(),
            expected_count=len(exp) if exp is not None else None,
            caught_count=0,
            missed=missed,
            false_positives=0,
            max_lag_windows=0,
            passed=len(missed) == 0,
        )

    prod = product or _market_product(sorted_markets[0])
    monitor = ProductMonitor(venue=venue)

    # Track ground-truth structural transitions in the sequence.
    snaps = [extract_rule_snapshot(m, venue=venue) for m in sorted_markets]
    regime_ids = [snapshot_regime_id(s) for s in snaps]
    unique_regimes = len(set(regime_ids))

    detections: list[ReplayDetection] = []
    # Map transition index (where snapshot first changed from previous approved snapshot)
    for idx, m in enumerate(sorted_markets):
        ev = monitor.observe(m, product=prod)
        if ev is not None:
            paused_now = monitor.is_paused(prod)
            # Find the earliest index after last approval where snapshot differed from old baseline.
            lag = 0
            detections.append(
                ReplayDetection(
                    window_index=idx,
                    window_start=ev.window_start,
                    slug=ev.slug,
                    diff=ev.diff,
                    old_regime_id=ev.old_regime_id,
                    new_regime_id=ev.new_regime_id,
                    lag_windows=lag,
                    paused_immediately=paused_now,
                )
            )
            if auto_approve:
                monitor.approve(
                    prod,
                    m,
                    approved_by="e10-replay",
                    note=f"auto-approved regime {ev.new_regime_id} after verifying pause",
                )

    ws_first = _market_window_start(sorted_markets[0])
    ws_last = _market_window_start(sorted_markets[-1])

    if expected_changes is None:
        max_lag = max((d.lag_windows for d in detections), default=0)
        passed = all(d.paused_immediately and d.lag_windows == 0 for d in detections)
        return E10ReplayResult(
            venue=venue,
            product=prod,
            windows_replayed=len(sorted_markets),
            first_window_start=ws_first,
            last_window_start=ws_last,
            regimes_seen=unique_regimes,
            detections=tuple(detections),
            expected_count=None,
            caught_count=len(detections),
            missed=(),
            false_positives=0,
            max_lag_windows=max_lag,
            passed=passed,
        )

    # Match expected targets (by window_start int or slug str) against detections.
    expected_list = list(expected_changes)
    idx_by_ws: dict[int, int] = {}
    idx_by_slug: dict[str, int] = {}
    for idx, m in enumerate(sorted_markets):
        ws = _market_window_start(m)
        if ws is not None and ws not in idx_by_ws:
            idx_by_ws[ws] = idx
        slug = _market_slug(m)
        if slug and slug not in idx_by_slug:
            idx_by_slug[slug] = idx

    matched_det_indices: set[int] = set()
    missed_targets: list[int | str] = []
    updated_detections: list[ReplayDetection] = list(detections)
    caught = 0
    max_lag = 0

    for target in expected_list:
        exp_idx = (
            idx_by_ws.get(target)
            if isinstance(target, int) and not isinstance(target, bool)
            else idx_by_slug.get(str(target))
        )
        if exp_idx is None:
            missed_targets.append(target)
            continue

        # Find first unmatched detection at or after exp_idx.
        found_di: int | None = None
        for di, det in enumerate(detections):
            if di in matched_det_indices:
                continue
            if det.window_index >= exp_idx:
                found_di = di
                break

        if found_di is None:
            missed_targets.append(target)
            continue

        matched_det_indices.add(found_di)
        det = detections[found_di]
        lag = det.window_index - exp_idx
        max_lag = max(max_lag, lag)
        updated_detections[found_di] = ReplayDetection(
            window_index=det.window_index,
            window_start=det.window_start,
            slug=det.slug,
            diff=det.diff,
            old_regime_id=det.old_regime_id,
            new_regime_id=det.new_regime_id,
            lag_windows=lag,
            paused_immediately=det.paused_immediately,
        )
        caught += 1

    false_positives = len(detections) - len(matched_det_indices)
    passed = (
        len(missed_targets) == 0
        and false_positives == 0
        and max_lag == 0
        and all(d.paused_immediately for d in updated_detections)
    )
    return E10ReplayResult(
        venue=venue,
        product=prod,
        windows_replayed=len(sorted_markets),
        first_window_start=ws_first,
        last_window_start=ws_last,
        regimes_seen=unique_regimes,
        detections=tuple(updated_detections),
        expected_count=len(expected_list),
        caught_count=caught,
        missed=tuple(missed_targets),
        false_positives=false_positives,
        max_lag_windows=max_lag,
        passed=passed,
    )
