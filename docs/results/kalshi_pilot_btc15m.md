# Kalshi BTC 15m maker census (pilot): Polymarket US stays the venue

**Context only.** Kalshi is not a venue we trade. This pilot asked whether Kalshi's KXBTC15M (same contract as Polymarket US BTC 15m: BRTI 60-second averages at open and close, a tie pays Up) would be a better venue. It would not: there is no maker edge where we would quote. The E2 gate still runs on Polymarket US recordings (`pl us-record`).

Data: 240 windows drawn at random from settled KXBTC15M windows starting 2026-11-24 16:00 to 2026-12-04 14:30 UTC. That's every print in each, 13.5M in all, with no block trades. The 30-day market list (2,840 windows) gives the volumes. Each Kalshi print names the taker's side, so maker P&L to settlement is exact per print. KXBTC15M charges makers no fee, so this is maker P&L net of fees. No incentive program was active, so nothing is added for one. Buckets, the window bootstrap and the E2 rule are the international census's own code and config. Reproduce with:

```sh
uv run python scripts/kalshi_pilot.py markets --days 30
uv run python scripts/kalshi_pilot.py trades     # the 240 tickers in scripts/kalshi_pilot_tickers.txt
uv run python scripts/kalshi_pilot.py census
```

## Result

| | Kalshi 15m | Intl 15m, fee 0.05 | Intl 5m, fee 0.05 |
|---|---|---|---|
| Windows | 240 | 963 | 2,886 |
| E2 target edge (c/contract) | **+0.12** | +0.50 | +0.45 |
| 95% interval | [-0.53, +0.77] | [-0.30, +1.25] | [+0.16, +0.76] |
| E2 rule | STOP (point < 0.3c, lower bound <= 0) | STOP (lower bound <= 0) | EXTEND |
| All makers, all buckets | +0.16 [-0.18, +0.49] | | |
| Contracts per window, all / target | 4.66M / 2.02M | | |

Maker edge by bucket (c/contract, 95% interval):

| Bucket | Edge | Bucket | Edge |
|---|---|---|---|
| \|p-0.5\| 0.00-0.10 | +0.13 [-0.63, +0.88] | 0-180 s | -0.07 [-1.76, +1.59] |
| 0.10-0.20 | -0.04 [-1.10, +1.00] | 180-360 s | -0.16 [-1.62, +1.27] |
| 0.20-0.30 | +0.30 [-1.26, +1.82] | 360-540 s | +0.18 [-0.86, +1.13] |
| 0.30-0.40 | +0.23 [-1.24, +1.56] | 540-720 s | +0.22 [-0.39, +0.83] |
| 0.40+ (46% of contracts) | +0.18 [+0.03, +0.33] | 720-810 s | +0.38 [+0.01, +0.79] |
| | | 810-900 s | +0.26 [+0.10, +0.45] |
| UTC 00-06 | +0.54 [-0.10, +1.20] | UTC 12-18 | -0.09 [-0.73, +0.53] |
| UTC 06-12 | -0.57 [-1.30, +0.09] | UTC 18-24 | +0.55 [-0.13, +1.16] |

The E2 target edge in 3-day blocks was +0.68, +0.81, -0.91 and +0.28: the sign is not stable.

## Size and depth next to Polymarket US

| | Kalshi 15m | Polymarket US 15m | Polymarket US 5m |
|---|---|---|---|
| Contracts per window (median) | 4.19M (p10 2.58M, p90 5.77M) | 158k | 208k |
| Notional per window (median) | about $2.2M | $77k | $98k |
| Contracts at the touch, bid / ask | about 6,900 / 6,400 | about 840 / 210 | |
| Spread at the touch (median) | 1c | 1c | |

Kalshi depth and spread come from 40 snapshots 15 s apart on 2026-12-04, sampled at both venues together. Polymarket US volumes come from public book stats (`sharesTraded`, `notionalTraded`) over 3 days of 288 windows each. VERIFY that `sharesTraded` counts each trade once.

## Reading

1. **No edge where we would quote.** The E2 target bucket is +0.12c, under the 0.3c Stop line and the ~0.25c break-even. The interval is wide (240 windows), but even its top (+0.77c) is about where the international 5m point estimate sits.
2. **A higher taker fee did not buy maker edge.** Kalshi's taker fee (0.07·p(1-p), rounded up per order) is the highest of the three venues, yet its makers earn the least. Queue depth is about 30 times Polymarket US's. That fits competition setting maker edge more than fee level does, and it weakens reading 3 of `census_30d_btc15m.md`. For Polymarket US, the hopeful sign is its thin books, not its fee.
3. **A newcomer would do worse than this average.** These numbers are for all makers. Joining behind about 7,000 contracts at the touch, our fills would be the last ones before the price moves through a level, which are the worst ones. Capacity was never the limit: the plan's largest size is about 171k contracts a day, and Polymarket US BTC already trades about 75M.
4. The only intervals clear of zero are at the extremes (|p-0.5| at least 0.4) and in the last 3 minutes. Most late-window contracts trade at extreme prices. These buckets are outside the E2 target or barely in it, and the international data showed the same shape. UTC 06-12 is negative again, as it was internationally.

## Terms of use (found Dec 6, 2026)

Kalshi's Developer Agreement limits API use to "facilitating a member's own trading on the Exchange" (section 3). It prohibits collecting or storing API data otherwise (3.1) and "benchmarking or competitive purposes" (3.5). This pilot used the API for exactly such a comparison. No further Kalshi data is collected, and Kalshi data is not a research source for Polymarket US. Whether to keep `data/kalshi/` is the user's decision.

## What Kalshi is still good for (only as a venue you trade on)

- **Order tools:** post-only, self-trade prevention, amend that keeps queue priority, order groups, and limits of 100 to 300 write tokens per second.
- **Interest:** 3.5% APY on cash.
- **Fallback venue:** if New York action blocks Polymarket US. Both venues are being sued by the New York AG (Kalshi on 2026-07-31, Polymarket US on 2026-09-24). Only the order gateway would change.

## Caveats

- **Pilot size:** 240 windows over 10 days, not the plan's 30 days. An edge of +0.7c is not ruled out.
- **No wallet split:** prints carry no account, so the concentration check can't run.
- **Polymarket US is still unmeasured:** its edge comes only from the international prior and thinner books. Its own E2 comes from `pl us-record` recordings.
