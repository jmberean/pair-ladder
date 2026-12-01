"""Finding Up/Down windows on Polymarket US from documented market fields, not slugs.

A market is an Up/Down window when assetPriceTerms.marketType is
ASSET_PRICE_MARKET_TYPE_UP_DOWN; asset.symbol and horizon say which one (e.g. "btc",
"5m"). windowStart/windowEnd bound the window; windowEnd is the settlement instant.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

UP_DOWN = "ASSET_PRICE_MARKET_TYPE_UP_DOWN"


@dataclass(frozen=True)
class Window:
    slug: str
    start: float
    end: float
    tick: float
    min_qty: float
    fee_coefficient: float | None
    raw: dict

    def seconds_left(self, now: float) -> float:
        return self.end - now


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def parse_window(m: dict) -> Window | None:
    a = m.get("assetPriceTerms") or {}
    if a.get("marketType") != UP_DOWN or not a.get("windowStart") or not a.get("windowEnd"):
        return None
    return Window(m["slug"], _ts(a["windowStart"]), _ts(a["windowEnd"]),
                  float(m.get("orderPriceMinTickSize") or 0.01),
                  float(m.get("minimumTradeQty") or 0.01),
                  m.get("feeCoefficient"), m)


def updown_windows(markets: list[dict], asset: str, horizon: str) -> list[Window]:
    out = []
    for m in markets:
        a = m.get("assetPriceTerms") or {}
        if (a.get("asset") or {}).get("symbol") != asset or a.get("horizon") != horizon:
            continue
        if m.get("closed") or m.get("status") not in (None, "MARKET_STATUS_OPEN"):
            continue
        if w := parse_window(m):
            out.append(w)
    return sorted(out, key=lambda w: w.start)


def current_window(windows: list[Window], now: float) -> Window | None:
    live = [w for w in windows if w.start <= now < w.end]
    return live[0] if live else None


def top_of_book(book: dict) -> tuple[float | None, float | None]:
    """Best Up bid and ask from GET /v1/markets/{slug}/book (bids/offers, px.value)."""
    def best(levels: list[dict], pick) -> float | None:
        px = [float(lv["px"]["value"]) for lv in levels or [] if float(lv.get("qty", 0)) > 0]
        return pick(px) if px else None
    return best(book.get("bids"), max), best(book.get("offers"), min)
