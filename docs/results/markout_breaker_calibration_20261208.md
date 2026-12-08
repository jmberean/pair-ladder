# Markout breaker calibration (BTC 5m, Dec 6 to 8)

Run 2026-12-08, UTC. Script `scripts/markout_breaker_calibration.py`; numbers in
`reports/markout_breaker_calibration.json` (one key per product). Research only: no orders, no
writes under `data/`, no config change.

## Answer

After a trip (the app's rule: the last 20 maker fills average below -1.0c at 5 s), market maker
markouts are not measurably worse than normal at any horizon from 0 to 60 minutes, measured per
fill. The point estimate is at baseline in the first 2 minutes (-0.08c, 95% interval -0.40 to
+0.22c) and around baseline or slightly above from 2 to 15 minutes. A 15-minute pause therefore
protects against nothing we can measure and costs about $0.05 to $0.10 per open market hour at our
size. One exception matters only if we size up: weighted by contracts instead of fills, the 2 to 5
minutes after a trip are worse (-0.2 to -0.5c against baseline in three of four BTC cuts).

Recommendations:
- `markout_pause_s`: set 120 s, not 900. The per-fill evidence favours no pause, since post-trip
  markouts are at baseline from the first 2 minutes. If the breaker keeps a pause, 120 s is the
  cheapest one: at most $0.025 per open hour in any BTC population. Going above 120 s is not
  supported.
- `markout_breaker_c` and `markout_n` (-1.0c over 20 fills): not sensible as a trip. A 20-fill
  average of these markouts has a spread of about 1.5c, so -1.0c is inside the noise. The rule
  trips on about 3 in 10 checks (about 1 per open hour per simulated maker). The live app already
  tripped once at -1.20c (run 20261208T031559Z-66676). If the breaker stays, -2.0c over 40 fills
  trips about 0.1 to 0.2 times per open hour and is rare enough to act as a backstop.
- Confidence: moderate, for BTC 5m only. The data cover about 14 to 17 open hours with 21 to 25
  hour clusters. Beyond 2 minutes the per-fill intervals rule out a post-trip deterioration above
  about 0.2c. In the first 2 minutes they do not rule out one of up to 0.4c. The contract-weighted
  2 to 5 minute dip is the result I would watch before any size increase. The alt markets are too
  thin to use (below).

## Data

- Population A, `tns`: Time & Sales fills (every fill, no side), 1,038,190 rows. Sides from
  `census/us_sides.infer_sides`: 706,001 rows from the retail print (exact), 208,902 from the quote
  rule, 123,219 tick-rule (dropped), 68 with no side. Covered windows: 171 (14.25 open hours,
  Dec 6 17:25 to Dec 7 21:57 UTC). Eligible in band: 284,406 fills.
- Population B, `exact`: retail stream prints with the exact taker side (811,727 rows, 140
  duplicate rows dropped: one repeated `trade_id` plus exact repeats in the old files). Covered
  windows: 209 (17.4 open hours, to Dec 8 01:30 UTC). Eligible in band: 242,403 fills.
- Books: OPEN rows only, 436,215 (1,689 dropped for a server clock more than 5 s from receive).
  Mids must be at most 2 s old: the band uses the mid just before the fill, and the markouts use
  the mid at +5 s and +30 s.
- Live: 91 maker fills in 77.1 open-window minutes (1.18 per open minute). The same fills over
  the whole run give 1.12 per wall-clock minute (131 fills over 117 run-minutes). Our 5 s markouts
  average +0.38c (129 marks), between the two populations (+0.23c and +0.57c).

A window is "covered" when it has OPEN books and at least one eligible fill. Periods are counted
in covered windows, so the rate and the post-trip windows use the same clock.

## Method

- Eligible fill: a maker fill, with the OPEN book mid just before it in the quoting band
  |mid - 0.5| in 0.2 to 0.4 (primary; 0.0 to 0.4 as a variant), more than 60 s before the window
  end. Markout = mid at +5 s minus price for a maker buy, price minus mid for a maker sell, in
  cents per contract (the app's sign). One record per fill (unweighted). Contract-weighted
  versions are in the JSON.
- Subsample: our fills are a Bernoulli thinning of the population at our measured rate (1.18 per
  open minute). The app's rule runs on that sample: rolling 20 fills, trip below -1.0c, pause
  15 min, window cleared, skipped fills inside the pause. 400 draws.
- Post-trip buckets use every population fill (not thinned) after each trip. Baseline is the
  unconditional mean of the same population. Intervals: percentile bootstrap over UTC hours
  (primary, 2000 reps), resampling clusters once for both post-trip and baseline so the
  difference is paired. Window-cluster intervals are in the JSON and have a similar width.
- Trips whose 60 minutes after them touch a closed or uncovered 5-minute slot are dropped from the
  bucket statistics (not from the trip rate).
- Cross-check: an edge trigger when the rolling 5-minute mean of all population markouts falls
  below the threshold (no thinning, no pause).
- Pause cost: a pause of L after a trip gains -p times the sum of markouts of the population fills
  it skips, in $ per open hour at one contract per fill (the markout is mid-based, so no fees or
  rebates).

## Results: BTC 5m

Post-trip markout minus baseline, cents per contract, 5 s, per fill, [95% hour-cluster interval]:

| minutes after trip | A in band | A 0.0 to 0.4 | B in band | B 0.0 to 0.4 |
|---|---|---|---|---|
| 0 to 2 | -0.08 [-0.40, +0.22] | +0.13 [-0.02, +0.29] | -0.03 [-0.45, +0.43] | +0.17 [-0.11, +0.51] |
| 2 to 5 | +0.11 [-0.13, +0.38] | +0.04 [-0.07, +0.14] | +0.35 [+0.03, +0.82] | +0.11 [-0.05, +0.28] |
| 5 to 10 | +0.14 [-0.02, +0.32] | -0.02 [-0.13, +0.07] | +0.15 [-0.14, +0.51] | +0.09 [-0.11, +0.29] |
| 10 to 15 | +0.11 [-0.14, +0.31] | +0.00 [-0.11, +0.12] | -0.06 [-0.23, +0.17] | -0.05 [-0.20, +0.09] |
| 15 to 30 | -0.03 [-0.22, +0.17] | +0.00 [-0.13, +0.12] | -0.00 [-0.22, +0.25] | +0.03 [-0.13, +0.19] |
| 30 to 60 | +0.04 [-0.12, +0.22] | -0.01 [-0.10, +0.08] | +0.07 [-0.12, +0.30] | +0.01 [-0.11, +0.12] |

Baseline 5 s markout (per fill): A in band +0.23c [+0.03, +0.43] (sd 6.8c); A wide +0.22c; B in
band +0.57c [+0.33, +0.77]; B wide +0.60c. Trips per open hour per simulated maker: 1.04 (A in
band), 1.11 (A wide), 0.91 (B in band), 0.97 (B wide). Thirty-second markouts show the same
pattern, with point estimates at or above baseline.

Contract-weighted (each fill weighted by its size), A in band: baseline +0.39c. Differences at 0 to
2, 2 to 5, 5 to 10, 10 to 15, 15 to 30 and 30 to 60 minutes are -0.14, -0.48 [-0.84, -0.15], -0.04,
+0.01, -0.10 and +0.03. Two to five minutes after a trip, contract-weighted markouts are -0.09c in
absolute terms. The same dip shows in A wide (-0.20 [-0.36, -0.05]) and B in band (-0.33
[-0.59, -0.07]); B wide is flat. Per fill, the same buckets are flat or positive. Our fills are one
contract, so the per-fill numbers govern our P&L. The contract-weighted dip matters if we quote
larger sizes, because big takers would then hit us more often in exactly that window.

Within A, markouts split by side source: retail-printed fills +0.51c, quote-rule fills -0.69c
(about 23% of in-band fills). The unprinted (quote-sided) flow carries the adverse selection; this
is the composition that any trip averages over.

Pause cost, $ per open hour (negative = pausing loses money), population A in band, per fill:

| pause | share of time paused | gain $/h [95% interval] |
|---|---|---|
| 2 min | 4% | -0.006 [-0.014, +0.004] |
| 5 min | 10% | -0.016 [-0.028, -0.004] |
| 10 min | 19% | -0.035 [-0.058, -0.014] |
| 15 min (app) | 26% | -0.057 [-0.094, -0.025] |
| 30 min | 42% | -0.076 [-0.123, -0.033] |

The 15-minute cost is negative in all four BTC populations, and its interval excludes zero in each
(A wide -0.051, B in band -0.095, B wide -0.105). At 1.18 fills per open minute, the current 900 s
setting costs about $0.06 per open hour, roughly $0.35 over a six-hour session.

Contract-weighted, the mean markout of the fills a pause skips against the fills kept (A in band):
at 2 minutes +0.46c against +0.39c (a cost); at 5 minutes +0.29c against +0.41c (skipping worse
volume); at 15 minutes +0.45c against +0.37c (a cost). The 5-minute reading flips with the weighting,
so it is not a case for a 5-minute pause. The 2- and 15-minute costs point the same way under both
weightings.

Sensitivity (population A in band; 0 to 2 minute difference, 5 s, per fill, [interval], trips per
open hour). Thresholds and windows do not change the answer; the most negative point estimate is
-0.09.

| threshold, fills | trips/h | 0 to 2 min |
|---|---|---|
| -0.5c, 10 | 1.96 | -0.02 [-0.24, +0.21] |
| -0.5c, 20 | 1.27 | -0.09 [-0.40, +0.21] |
| -0.5c, 40 | 0.69 | +0.09 [-0.14, +0.31] |
| -1.0c, 10 | 1.77 | -0.04 [-0.24, +0.18] |
| -1.0c, 20 (app) | 1.04 | -0.08 [-0.40, +0.22] |
| -1.0c, 40 | 0.48 | +0.14 [-0.06, +0.33] |
| -2.0c, 10 | 1.33 | -0.01 [-0.24, +0.21] |
| -2.0c, 20 | 0.58 | -0.02 [-0.35, +0.29] |
| -2.0c, 40 | 0.16 | +0.17 [-0.07, +0.40] |

Across all 1,080 bucket intervals in the JSON (all products, sources, bands, 5 s and 30 s,
sensitivity and cross-check), 14 lie entirely below zero and 58 entirely above. Most of the
below-zero ones are ETH and XRP. The three BTC below-zero intervals are in the direct cross-check
for the wide band at -1.0c (30 to 60 min, -0.14) and -2.0c (5 to 10 min, -0.29; 15 to 30 min,
-0.51). The -2.0c direct trigger has only 10 wide-band events in 14 hours, so its intervals are not
reliable; the -1.0c direct trigger in band is a mixed picture across buckets.

## Alt markets (short; not for decisions)

ETH 5m and XRP 5m use the BTC arrival rate, which is a large share of their thin flow, so the trip
rates there are not representative. XRP's post-trip markouts sit above baseline in the first 2
minutes in three of four cuts (+1.4c to +2.8c, wide intervals), and the other buckets are mixed.
ETH shows a non-significant dip after trips: -0.8c in the first 2 minutes in the in-band Time &
Sales cut (interval -2.1 to +0.2c), and -0.2c in the first 2 minutes and -0.6c from 2 to 5 minutes in the
in-band retail-print cut (neither significant). Eight ETH and three XRP intervals fall entirely below zero,
with no consistent direction. The alts cannot inform the BTC breaker.

## Caveats

- Our resting fills are not a random sample of market maker fills. We are the stale quote that
  takers choose to hit, so our adverse selection may be larger than the population average. Our
  live markouts (+0.38c) are not worse than the population, which is reassuring but not proof.
- The quote rule is validated (95 to 99%) only on fills the retail stream printed. Its -0.69c on
  unprinted fills is consistent with informed flow, but is not checked against a side source.
- About 14 to 17 open hours, mostly one weekend day, give 21 to 25 hour clusters. The intervals are
  approximate, and a regime that the data never saw could differ.
- Markouts use book mids. They exclude fees, rebates and inventory, so the pause cost is a markout
  cost, not net P&L.
- The live rate (1.18 per open minute) rests on 91 fills and moves as the run continues. A rate of
  half that changes trips per hour but not the post-trip answer (sensitivity in the JSON).
- Premise check: at 1.18 fills per open minute, 20 fills take about 17 open minutes, not 30 to 60.
- Weighting: the per-fill and contract-weighted readings disagree at 2 to 5 minutes and at 5-minute
  pauses. The per-fill view is the one that matches our 1-contract fills; the contract view is the
  check for any size increase.

## App findings (reported, not fixed)

1. Taker exits feed the breaker. `strategy/live/app.py` `_markouts` (around line 1200) passes each
   fill in `self.fills` to `risk.on_markout`, and taker exit fills are appended there too (line
   ~940). A flatten pays the touch, so its 5 s markout is negative by construction. Only ghost and
   estimated fills are excluded. Three exits so far (Dec 7). Suggest feeding maker fills only.
2. Stale marks. `venues/pm_us/books.py` `mid_at` returns the last frame at any age. The breaker
   does not check `mid_age_s`. Book gaps of up to about 73 s appear in the recorded data. The census
   uses a 2 s bound. `kpi.FRESH_BOOK_S` (1.0 s) is defined but not used anywhere in `strategy/live`.

## Reproduce

    uv run python scripts/markout_breaker_calibration.py --products btc-5m,xrp-5m,eth-5m

About 30 seconds with 400 draws. The live rate is read from `data/live_us/live/` at run time, so
the numbers above are from the run generated 2026-12-08 03:53 UTC (only the wall-clock live rate
and the colour markout move as the live run continues; the calibration fields are fixed by the
data window).
