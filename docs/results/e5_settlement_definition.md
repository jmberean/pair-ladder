# E5, part 1: the settlement rule checked on every BTC window (Nov 22 to Dec 6, 2026)

**Result: the rule holds on all 5,402 windows.** K is the official settlement series one
second before the window starts. The close is the series one second before the window
ends. A tie pays Up.

Source: the venue's public `GET /v1/asset-prices/history` (bucket 1S, `from`/`to` in epoch
seconds), the rolling 60-print BRTI average. Windows: every settled BTC 5m (4,050) and 15m
(1,352) window starting 2026-11-21 22:00 to 2026-12-06 22:00 UTC.

| Check | BTC 5m | BTC 15m |
|---|---|---|
| Stamped `price_to_beat` = series at windowStart - 1 s, to the cent | 4,050 / 4,050 | 1,352 / 1,352 |
| Outcome = (series at windowEnd - 1 s >= K) | 4,050 / 4,050 | 1,352 / 1,352 |
| Same, at windowEnd instead (alignment check) | 4,042 / 4,050 | 1,350 / 1,352 |
| Windows closing within $0.50 of K | 26 | 5 |
| Candles averaging fewer than 60 prints | 0 of 1.3M seconds | |

The end-instant mismatches confirm that the closing average ends at windowEnd - 1 s.

**What is still open in E5:** reproducing K and the close from our own BRTI proxy (the
plan's rule is 100% match), and the nowcast residuals. The proxy has run continuously
since Dec 6 22:10 UTC; compare its 60-print average to this series once a few days exist.

Reproduce: `uv run python scripts/e5_settlement_check.py` (caches the series under
`data/us/asset_prices/btc/`; about 360 requests at 2 a second on a cold cache).
