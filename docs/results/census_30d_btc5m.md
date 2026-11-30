# 30-day maker census: international BTC 5m

**Context only.** This is Polymarket International data: a Chainlink oracle and a different fee schedule from Polymarket US. The E2 gate runs on Polymarket US data (plan section 11). These results are priors.

Data: windows starting 2026-10-31 00:00 to 2026-11-30 16:55 UTC. That's 8,816 resolved windows, 13.5M taker fills and $209M of taker notional. Backfill: 67,695 requests, zero 429s. 25 windows on Nov 1 (04:55 to 07:00 UTC) had no market. Reproduce with:

```sh
uv run pl backfill --product btc-5m --start 2026-10-31T00:00 --end 2026-11-30T17:00
uv run pl census --product btc-5m --start 2026-10-31T00:00 --end 2026-11-30T17:00 --no-wallets
```

## Two rule regimes, never pooled

The metadata diff found one rule change: on **2026-11-20 16:15 UTC** the taker fee rate went from **0.01 to 0.05** (`fee_schedule`, `fee_type`).

| | Regime A (fee 0.01) | Regime B (fee 0.05) |
|---|---|---|
| Windows | 5,930 | 2,886 |
| Taker notional per window | $24,364 | $22,393 |
| Maker gross edge, all fills | +0.05c/share, 95% [-0.10, +0.18] | **+0.29c/share**, 95% [+0.14, +0.45], t 3.80 |
| Estimated taker fees | 0.13c/share | 0.66c/share |
| **E2 target buckets** (p 0.2 to 0.8, inside window, more than 15 s left) | **-0.21c**, 95% [-0.47, +0.05] | **+0.45c**, 95% [+0.16, +0.76] |
| E2 rule | STOP | EXTEND (between the Stop and Go bands) |

### By distance from 50c (c/share)

| abs(p - 0.5) | A | B |
|---|---|---|
| under 0.10 | -0.42 | -0.13 |
| 0.10 to 0.20 | -0.25 | +0.52 |
| 0.20 to 0.30 | +0.32 | +1.10 |
| 0.30 to 0.40 | +0.38 | +0.46 |
| 0.40 and over | +0.20 | +0.13 |

### Weekly blocks, E2 target buckets (phase 1b requires the sign to be stable in at least 3 of 4 blocks)

| Block (UTC) | Fee | Windows | Edge | 95% CI |
|---|---|---|---|---|
| Oct 31 to Nov 5 | 0.01 | 1,703 | +0.02c | [-0.44, +0.49] |
| Nov 6 to Nov 12 | 0.01 | 2,016 | -0.37c | [-0.92, +0.11] |
| Nov 13 to Nov 20 16:15 | 0.01 | 2,211 | -0.26c | [-0.69, +0.14] |
| Nov 20 16:15 to Nov 24 | 0.05 | 1,434 | **+0.81c** | [+0.46, +1.17] |
| Nov 25 to Nov 30 | 0.05 | 1,452 | +0.08c | [-0.40, +0.55] |

## Reading

1. **At the low fee, makers as a group did not earn an edge where a quoter would trade.** Regime A is a STOP by the plan's rule. Two of its three blocks are negative and none is significantly positive.
2. **At the higher fee, maker edge is positive but not yet stable.** Regime B's 10 days pass the "lower bound above 0" test, but one block carries most of it (+0.81c, then +0.08c), and it has only two blocks so far. By the plan's rule that's EXTEND, not GO.
3. **Near 50c is negative in both regimes.** That's where most of a symmetric quoter's fills land. This matches the review's one-day finding.
4. **Hypothesis (not established): taker fees matter.** A higher taker fee may deter the fastest, best-informed takers, which would raise maker edge. If so, it matters for Polymarket US: the API taker Theta of 0.0695 is above 0.05, but the 70% API taker rebate running until Dec 31, 2026 brings the net cost down to about 0.021. That is closer to regime A. Effective taker cost should be tracked as a regime variable.

## Not yet done

- Maker-wallet split for 30 days. It needs about 37M full-feed records, so it should run per week instead of in one load.
- BTC 15m census.
- Regime B continues: rerun weekly until it has at least 4 blocks.
