# Polymarket US maker census, BTC 5m and 15m (provisional: inferred sides)

> **Update, Dec 6:** scored on Polymarket US's own stream-sided prints, the tick rule used for every side here is right on only **77%** of fill groups (quote rule 95 to 99%), not the 93.5% measured on Kalshi. The bias in the numbers below is unknown in size and sign, and the "+0.29c adjusted" figure in Reading 1 no longer holds. See `docs/results/e3_first_run_20261206.md`. Rerun with quote-rule sides once books are recorded all day.

**First E2 numbers on the venue we would trade.** All sides are inferred. These numbers average every maker; our own back-of-queue fills (E3) are not measured yet. They are evidence, not the gate.

Data: trading days Nov 22 to Dec 5, 2026 (windows 2026-11-21 22:00 to 2026-12-05 22:00 UTC), all inside the 70% API taker rebate program, so one fee regime.
- **Fills:** every fill from the daily Time & Sales file (`pl us-tns`). On 24 checked windows, per-window sums equal the venue's final `sharesTraded` exactly.
- **Outcomes:** settled market records (`pl us-settle`; 4,960 windows, no errors).
- **Coverage:** 4,007 of 4,032 BTC 5m windows and 1,337 of 1,344 15m windows had settled records with fills.
- **Reproduce:**

```sh
uv run pl us-tns --start 2026-11-22 --end 2026-12-05
uv run pl us-settle --start 2026-11-22 --end 2026-12-05 --products btc-5m,btc-15m
uv run pl us-census --product btc-5m --start 2026-11-21T22:00 --end 2026-12-05T22:00
uv run pl us-census --product btc-15m --start 2026-11-21T22:00 --end 2026-12-05T22:00
```

## How sides were inferred, and how good that is

Time & Sales has no side. These days predate our recordings, so every side comes from the tick rule:
- Fills at the same nanosecond in one market are one aggressor order.
- That order's volume-weighted price is compared with the previous order's.
- A zero tick carries the last side.

The rule was scored on Kalshi's identical BRTI contract, where every print names its taker (40 random KXBTC15M windows, 2.26M fills). It was correct on **93.5% of fills and 86.3% of contracts overall**, and **94.2% of fills and 93.7% of contracts in the E2 target bucket**.

**These accuracy figures came from stored Kalshi API data, which Kalshi's terms limit to trading on Kalshi (see `docs/results/idea_scan_vetting.md`). They are superseded once `pl us-match` scores the rule on Polymarket US's own stream-sided prints (Dec 6 onward), and Kalshi data is not used again.**

A misclassified fill flips the sign of its P&L. So, if errors are unrelated to P&L, the measured edge is about (1 - 2 x 0.063) = 0.87 of the true edge in the target bucket. True edge would then be about 15% larger than shown.

**A warning from the first run.** A "sweep" rule (last against first price within an order) ran ahead of the tick rule at first. On Kalshi it was right on only **42%** of fills, because rows sharing a timestamp are not listed in execution order. With it in, BTC 5m read **-0.10c**. Without it, the same data reads **+0.25c**. The sign of a maker census depends entirely on side quality. The sweep rule is now diagnostic only (`census/us_sides.py`).

## Result

| | BTC 5m | BTC 15m |
|---|---|---|
| Windows | 4,007 | 1,337 |
| Taker notional per window | $84.7k | $67.5k |
| E2 target edge (c/contract) | **+0.25** | **+0.14** |
| 95% window bootstrap | [+0.08, +0.41] | [-0.13, +0.41] |
| 95% day-cluster bootstrap | [+0.05, +0.44] | [-0.19, +0.45] |
| E2 rule | STOP (point < 0.3c), lower bound > 0 | STOP |
| Weekly blocks positive | 2 of 2 | 2 of 2 |
| Markout 5 s / 30 s / 60 s | +0.13 / +0.21 / +0.20 | +0.09 / +0.19 / +0.24 |
| All buckets, all makers | +0.27 | +0.29 |

Edge by |p - 0.5| (c/contract, 95% window bootstrap):

| Bucket | BTC 5m | BTC 15m |
|---|---|---|
| 0.00-0.10 | +0.10 [-0.17, +0.38] | -0.02 [-0.43, +0.42] |
| 0.10-0.20 | +0.18 [-0.09, +0.48] | -0.09 [-0.55, +0.39] |
| 0.20-0.30 | **+0.54 [+0.24, +0.82]** | **+0.63 [+0.13, +1.15]** |
| 0.30-0.40 | **+0.49 [+0.24, +0.75]** | **+0.95 [+0.48, +1.38]** |
| 0.40+ | +0.22 [+0.09, +0.36] | +0.28 [+0.05, +0.55] |

## Reading

1. **There is maker edge on Polymarket US, unlike Kalshi.** It is about the size of the international 5m prior (+0.45c), and BTC 5m's lower bound clears zero. Adjusted for side errors at the Kalshi accuracy, the 5m point was about +0.29c: at the Stop line, short of Go (0.5c). That adjustment is withdrawn (update at the top).
2. **The edge sits away from 50c.** Near 50c (|p - 0.5| < 0.2) it is about +0.1c or below. Between 0.2 and 0.4 away it is +0.5c to +0.95c. That fits the latency argument: price sensitivity, and so adverse selection, peak at 50c. A quoting band of |p - 0.5| between 0.2 and 0.4 would be a new target to test, not an established one. It was found by looking, so it needs an out-of-sample check on later days.
3. **Markouts agree in sign and are much tighter.** The 5 s markout is +0.13c [+0.09, +0.16] on 5m.
4. **This is the average maker.** The largest makers may be paid rebates (up to about 0.26c) and sit at the front of the queue. Our fills would come from the back. E3 (`pl us-e3`) on recorded books is the test that matters next.

## Caveats

- **Sides are inferred.** Scored on Polymarket US prints recorded on Dec 6 (`pl us-match --day 2026-12-06`), the tick rule is right on 77.4% (5m) and 76.3% (15m) of stream-sided fill groups. Those groups are not a random sample of all fills.
- **The data is short.** It covers 14 days, one fee regime (70% taker rebate to Dec 31) and two weekly blocks. Phase 1b wants 3 of 4 blocks positive. Results after Jan 1 are a new regime. The fee page also carries an unlabeled note effective Nov 25, 21:45 ET (plan open question 13). If it changed app/web taker fees, these days span two app-fee regimes. Split there (Dec 6), the E2 target holds on BTC 5m (+0.24c before, +0.25c after) but flips on BTC 15m: -0.56c [-1.14, +0.01] over the 4 days before, +0.39c [+0.09, +0.71] over the 10 after (`scripts/us_census_cuts.py`).
- **The positive bands were found in this data.** Treat them as a hypothesis for later days.

## Time of day and time in window (all buckets, all makers, same data)

| | BTC 5m | BTC 15m |
|---|---|---|
| 00-06 UTC | +0.22 [+0.04, +0.40] | +0.37 [+0.05, +0.73] |
| 06-12 UTC | **+0.47 [+0.24, +0.70]** | +0.38 [+0.07, +0.71] |
| 12-18 UTC | +0.16 [-0.05, +0.38] | **-0.05 [-0.39, +0.29]** |
| 18-24 UTC | +0.25 [+0.07, +0.44] | +0.41 [+0.02, +0.80] |

On Polymarket US, 06-12 UTC is the best block, not the worst. It was negative on Kalshi and the international venue, so that pattern does not carry over. The weakest block is 12-18 UTC, US morning to early afternoon.

Into the window, BTC 5m: first minute **+0.55 [+0.25, +0.84]**, then +0.18 to +0.25, and the last 30 s **-0.05 [-0.28, +0.18]**. BTC 15m: flat at about +0.2, with 720-810 s at +0.51 [+0.10, +0.91].

These cells were picked out of many in 14 days. Any rule built on them (moneyness band, first minute, hours) needs a pre-registered test on days not used to find it: Dec 6 onward.

## Other coins

Per-window taker notional from Time & Sales, Nov 22 to Dec 5. Spreads and touch size are from books recorded Dec 6, 60 s after open to 15 s before close:

| Product | Median per window | Windows at or above $2.3k | Median spread | Median touch size |
|---|---|---|---|---|
| BTC 5m | $82k | 100% | 1c | 317 / 320 |
| BTC 15m | $64k | 100% | 1c | 462 / 350 |
| ETH 5m | $1.4k | 29% | 2c | 40 / 40 |
| ETH 15m | $4.5k | 74% | 1c | 60 / 160 |
| SOL 5m | $0.6k | 5% | 3c | 29 / 31 |
| SOL 15m | $0.6k | 4% | 2c | 10 / 9 |
| XRP 5m | $0.8k | 9% | 2c | 59 / 59 |
| XRP 15m | $0.75k | 7% | 3c | 15 / 9 |

The share of windows above the floor is the same in US hours (13-04 UTC) and outside them. Opening spreads match later ones: BTC is 1c from the first 15 s, and the others widen by at most 1c.

**ETH 15m is the only coin product usually above the floor, and its census shows no edge:** E2 target -0.10c [-0.46, +0.24] (1,337 windows; 5 s markout -0.08c [-0.14, -0.00]). The other coins are out.
