"""Finding Up/Down windows on Polymarket US from documented market fields, not slugs.

A market is an Up/Down window when assetPriceTerms.marketType is
ASSET_PRICE_MARKET_TYPE_UP_DOWN; asset.symbol and horizon say which one (e.g. "btc",
"5m"). windowStart/windowEnd bound the window; windowEnd is the settlement instant.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime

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

    @property
    def rules_ok(self) -> bool:
        """True when the market states every rule quoting depends on: a tick in (0, 0.05], a
        positive minimum quantity and a fee coefficient."""
        return (0.0 < self.tick <= 0.05 and self.min_qty > 0
                and self.fee_coefficient is not None)


def _ts(s: str) -> float:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


def _rule(m: dict, key: str) -> float | None:
    """A numeric trading rule from the market, or None when it is missing or not a finite
    number (audit #33: a missing rule is refused, never defaulted)."""
    v = m.get(key)
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def parse_window(m: dict) -> Window | None:
    """The Up/Down window a market describes, or None. A missing trading rule reads as 0 (tick,
    minimum quantity) or None (fee coefficient); `Window.rules_ok` is then False and nothing is
    quoted or sent on that window (audit #33: refuse, never default)."""
    a = m.get("assetPriceTerms") or {}
    if a.get("marketType") != UP_DOWN or not a.get("windowStart") or not a.get("windowEnd"):
        return None
    tick = _rule(m, "orderPriceMinTickSize")
    min_qty = _rule(m, "minimumTradeQty")
    fee = _rule(m, "feeCoefficient")
    return Window(m["slug"], _ts(a["windowStart"]), _ts(a["windowEnd"]),
                  tick if tick is not None else 0.0,
                  min_qty if min_qty is not None else 0.0, fee, m)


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


def book_age_s(book: dict, now: float) -> float | None:
    """Seconds since the book's `transactTime` (ISO, ns precision), or None if absent.

    On Dec 6, 2026 the venue's book data froze for hours (WebSocket and REST alike) while
    trades kept printing, so an old snapshot means the book cannot be trusted (plan 7.1).
    """
    t = book.get("transactTime")
    if not t:
        return None
    head, _, frac = t.rstrip("Z").partition(".")
    ts = datetime.fromisoformat(head + "+00:00").timestamp()
    return now - (ts + (float("0." + frac) if frac else 0.0))


def top_of_book(book: dict) -> tuple[float | None, float | None]:
    """Best Up bid and ask from GET /v1/markets/{slug}/book (bids/offers, px.value)."""
    def best(levels: list[dict], pick) -> float | None:
        px = [float(lv["px"]["value"]) for lv in levels or [] if float(lv.get("qty", 0)) > 0]
        return pick(px) if px else None
    return best(book.get("bids"), max), best(book.get("offers"), min)


SLUG_PREFIX = {"btc": "cpc-btc-updown-", "eth": "cpceth-eth-updown-",
               "sol": "cpcsol-sol-updown-", "xrp": "cpcxrp-xrp-updown-"}
HORIZON_S = {"5m": 300, "15m": 900, "1h": 3600}


def horizon_seconds(horizon: str) -> int:
    """Window length of an Up/Down horizon whose windows align to it in UTC ("5m", "15m",
    "1h"). Daily windows run 17:00 to 17:00 ET, not from UTC midnight, so "1d" is refused
    rather than looked up at the wrong time."""
    if horizon not in HORIZON_S:
        raise ValueError(f"horizon {horizon!r}: window lookup supports {sorted(HORIZON_S)}")
    return HORIZON_S[horizon]


def slug_for(asset: str, horizon: str, start: float) -> str:
    """Slug of the window starting at `start`, e.g. cpc-btc-updown-5m-2026-12-06-2245z."""
    t = datetime.fromtimestamp(start, UTC)
    return f"{SLUG_PREFIX[asset]}{horizon}-{t:%Y-%m-%d-%H%M}z"


def accept_window(m: dict, asset: str, horizon: str) -> Window | None:
    """A market fetched by slug counts only if its own fields say it is that window."""
    a = m.get("assetPriceTerms") or {}
    if (a.get("asset") or {}).get("symbol") != asset or a.get("horizon") != horizon:
        return None
    return parse_window(m)


async def window_at(client, asset: str, horizon: str, now: float, ahead: int = 0
                    ) -> Window | None:
    """The window live at `now` (ahead=1: the next one), by slug lookup.

    The open-markets listing is served from a cache and can miss a window that has
    opened (Dec 6, 2026: 1,653 crypto markets listed, no BTC 5m), so look it up directly.
    """
    step = horizon_seconds(horizon)
    start = (int(now) // step + ahead) * step
    try:
        m = await client.market(slug_for(asset, horizon, start))
    except Exception:
        return None
    return accept_window(m, asset, horizon) if m else None
