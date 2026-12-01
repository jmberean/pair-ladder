# 30-day maker census: international BTC 15m

**Context only.** This is Polymarket International data: a Chainlink oracle and a different fee schedule from Polymarket US. The E2 gate runs on Polymarket US data (plan section 11). These results are priors.

Data: windows starting 2026-10-31 00:00 to 2026-11-30 16:45 UTC. That's 2,939 resolved windows of 2,948, with 2.4M taker fills and $44.6M of taker notional. Backfill: 15,507 requests, zero 429s, 3 transport errors (all retried). 9 windows on Nov 1 had no market, the same outage as BTC 5m. Reproduce with:

```sh
uv run pl backfill --product btc-15m --start 2026-10-31T00:00 --end 2026-11-30T17:00
uv run pl census --product btc-15m --start 2026-10-31T00:00 --end 2026-11-30T17:00
```

## Result next to BTC 5m

The fee change on Nov 20 (taker rate 0.01 to 0.05) splits both products into two rule regimes, which are never pooled.

| | 15m, fee 0.01 | 15m, fee 0.05 | 5m, fee 0.01 | 5m, fee 0.05 |
|---|---|---|---|---|
| Windows | 1,976 | 963 | 5,930 | 2,886 |
| E2 target edge (c/share) | +0.12 | **+0.50** | -0.21 | **+0.45** |
| 95% interval | [-0.39, +0.62] | [-0.30, +1.25] | [-0.47, +0.05] | [+0.16, +0.76] |
| E2 rule | STOP | STOP (lower bound <= 0) | STOP | EXTEND |
| Weekly blocks positive | 2 of 3 | 2 of 2 | 0 of 3 | 2 of 2 |
| Top 10 makers / rest | +0.48 / -0.04 | +0.33 / **+0.55** | +0.22 / -0.33 | +0.85 / +0.33 |
| Concentration flag | YES | no | YES | no |

## Reading

1. **15m tells the same story as 5m, with less precision.** In the low-fee period, edge is near zero and concentrated in the biggest makers. In the 0.05-fee period, the point estimate (+0.50c) is close to 5m's (+0.45c), and makers outside the top 10 earn it too.
2. **15m fails the E2 rule only on width.** 963 windows give an interval about 2.5 times wider than 5m's. Every 15m window counts as one observation, so 15m needs three times as many days to reach the same window count (plan section 12).
3. **The fee-level hypothesis holds on a second product.** Higher taker fees go with better maker edge. That is relevant to Polymarket US, where the API taker fee is higher still (Theta 0.0695, or 0.11 as the markets report; see `docs/mvp_live_us.md`) but 70% of it is rebated until Dec 31.
4. Hour of day differs between products and periods with no consistent pattern; the buckets are too thin to read.
