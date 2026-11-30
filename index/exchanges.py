"""Public order-book fetchers for BRTI constituent exchanges (read-only, no keys).

Each parser returns (bids, asks) as lists of (price, size) floats in any order;
index.brti.clean_book sorts and screens them.
"""

from __future__ import annotations

from collections.abc import Callable

Levels = list[tuple[float, float]]


def _pairs(xs, pi=0, si=1) -> Levels:
    return [(float(x[pi]), float(x[si])) for x in xs]


def _dicts(xs, pk, sk) -> Levels:
    return [(float(x[pk]), float(x[sk])) for x in xs]


def coinbase(d: dict) -> tuple[Levels, Levels]:
    return _pairs(d["bids"]), _pairs(d["asks"])


def kraken(d: dict) -> tuple[Levels, Levels]:
    if d.get("error"):
        raise ValueError(f"kraken error {d['error']}")
    (book,) = d["result"].values()
    return _pairs(book["bids"]), _pairs(book["asks"])


def bitstamp(d: dict) -> tuple[Levels, Levels]:
    return _pairs(d["bids"]), _pairs(d["asks"])


def gemini(d: dict) -> tuple[Levels, Levels]:
    return _dicts(d["bids"], "price", "amount"), _dicts(d["asks"], "price", "amount")


def cryptocom(d: dict) -> tuple[Levels, Levels]:
    if d.get("code") != 0:
        raise ValueError(f"crypto.com code {d.get('code')}")
    (book,) = d["result"]["data"]
    return _pairs(book["bids"]), _pairs(book["asks"])


def bullish(d: dict) -> tuple[Levels, Levels]:
    return (_dicts(d["bids"], "price", "priceLevelQuantity"),
            _dicts(d["asks"], "price", "priceLevelQuantity"))


def lmax(d: dict) -> tuple[Levels, Levels]:
    if d.get("status") not in (None, "OPEN"):
        raise ValueError(f"lmax status {d.get('status')}")
    return _dicts(d["bids"], "price", "quantity"), _dicts(d["asks"], "price", "quantity")


PARSERS: dict[str, Callable[[dict], tuple[Levels, Levels]]] = {
    f.__name__: f for f in (coinbase, kraken, bitstamp, gemini, cryptocom, bullish, lmax)
}
