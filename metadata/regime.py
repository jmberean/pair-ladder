"""Rule regimes and market-to-market diffs (plan_v2.md section 7.2).

A regime is the set of rule fields that change what a fill is worth. Statistics are
never pooled across regimes (CLAUDE.md: "no pooling across rule regimes").
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping

# Fields of a MarketRecord that define the trading rules. Window-specific fields
# (slug, times, token ids, outcome) are excluded.
#
# Tick is NOT here: on the international venue the tick narrows (0.01 -> 0.001) when the
# price nears 0 or 1, so Gamma's orderPriceMinTickSize read after resolution reflects
# the window's final price, not a rule. It is still recorded on every market row.
# On Polymarket US, tick is a rule and must be diffed from live instrument metadata.
RULE_FIELDS = (
    "fee_schedule",
    "fee_type",
    "min_size",
    "crypto_market_config",
    "resolution_source",
    "description_sha256",
)


def rule_fields(market: Mapping) -> dict:
    return {k: market[k] for k in RULE_FIELDS}


def regime_id(market: Mapping) -> str:
    blob = json.dumps(rule_fields(market), sort_keys=True, default=str)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def diff(prev: Mapping, cur: Mapping) -> dict[str, tuple[object, object]]:
    """Rule fields that differ between two markets of the same product."""
    return {k: (prev[k], cur[k]) for k in RULE_FIELDS if prev[k] != cur[k]}


def changes(markets: Iterable[Mapping]) -> list[dict]:
    """Walk markets in window order and list every rule change.

    In live use any change pauses the product until approved by hand. In research
    it marks a regime boundary.
    """
    out = []
    prev = None
    for m in sorted(markets, key=lambda m: m["window_start"]):
        if prev is not None:
            d = diff(prev, m)
            if d:
                out.append({"window_start": m["window_start"], "slug": m["slug"], "diff": d})
        prev = m
    return out
