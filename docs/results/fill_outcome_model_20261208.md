# Fill outcome model: does a causal model beat the trend guard? (BTC 5m, Dec 6 to 7, 2026)

Research only. Script `scripts/fill_outcome_model.py`; all numbers in `reports/fill_outcome_model.json`.
No orders, no network, no writes under `data/`, no config or strategy changes. Run time about 7 minutes:
`uv run python scripts/fill_outcome_model.py` (1,000 window-bootstrap draws; `--quick` for a short check).

## Answer

The logistic model is the best filter on the pooled data, but the margin is small and it does not hold
up everywhere. At 25% skip it beats the deployed trend guard by +1.8c per fill (interval -0.1 to +3.7) and
+8c per window at our live fill rate (interval +2.9 to +13.6). Per fill that is not significant against the
trend, and it is not better in two of the six time blocks. On our own 76 in-band live fills the model did not
beat the simpler price and index rules, and the trend guard did no good there (-2.0c at 25% skip, wide interval).
The most consistent signal is index vs K in z units; the trend's contribution is secondary.

Recommendation: keep the trend guard as deployed, do not switch to the model yet, and gather 3 to 5 more
trading days before deciding. Test the logistic model, the index-vs-K rule and the favourite-side rule
(below) against the trend guard on that data. A model should replace the guard only if it beats it per
fill with an interval above zero, and on live fills in the hundreds.

## Data

- Population: every Time & Sales fill on the Dec 6 and Dec 7 trading-day files (2.52M rows). Taker side
  from the stream print (722k rows) or the quote rule (209k rows); tick-rule sides (1.59M rows) dropped
  (`census/us_sides.py`). The maker is on the other side of the taker.
- Period with book, index, K and Coinbase data: 2026-12-06 17:26 to 2026-12-07 21:58 UTC. Time & Sales for
  Dec 8 does not exist yet, so Dec 8 is only used for the live check.
- 840,809 fills in windows more than 60 s before close (all bands). 468,747 have complete core features
  (book, index, K, Coinbase, 60 s venue trend). Missing: windows with no book, the first 60 s of each window,
  and 27 markets with no K.
- Primary band |mid - 0.5| in 0.2 to 0.4: 204,768 complete fills. Pooled out-of-sample test: 196,123 fills in
  128 windows, six 3-hour test blocks after a 4-hour warm-up. Wide band 0.0 to 0.4: 363,457 fills.
- Static 60/40 split by window (cross-check): test 85,066 fills in 55 windows.
- Live: 207 fill records; 182 maker fills used (3 ghosts, 2 estimated-time fills and 20 fills in flattened
  windows excluded). 76 are in the band, have complete features and a known outcome, across 15 windows. The
  live files were still growing (159 maker fills at the first read, 182 at the final run).

## Method

- Features use only data received at or before fill time minus 45 ms. Checked on the data: book frames
  arrive 23 to 150 ms after their venue timestamp (median 43 ms), and no print arrives before its trade (99%
  arrive at least 31 ms after), so the cut keeps out the fill's own print and any book update caused by the fill.
- Features: venue mid change over 5, 15, 30 and 60 s, signed with us; index (BRTI proxy) minus K in bp and
  in z units (distance over recent 5-minute index volatility); seconds left; |mid - 0.5|; spread; quote
  distance behind mid; maker side; touch and level 2 to 3 depth (own and opposite side); touch imbalance with
  us; signed stream flow over 1, 5 and 30 s with us; venue range over 30 s; seconds since the last 2c move;
  Coinbase spot move over 1, 5 and 30 s with us; hour of day. Time & Sales volume over 5 and 30 s is in the
  "full" set only: that file is published the next day, so the live app cannot use it. Dropping it changes the
  logistic's economics by under 0.5c per fill (full +2.00 and +3.54c at 10% and 25% skip; live +1.62 and +3.00c),
  so it adds little.
- Labels: settlement P&L in cents per contract, side x (outcome - price) x 100; win = P&L > 0. Also a 30 s
  markout on the venue mid.
- Models: the trend guard as a score (60 s venue mid change, with us); a price rule (the maker side's implied
  win probability: mid for a buy, 1 - mid for a sell); an index-vs-K rule (index vs K in z units); L2 logistic
  regression (scipy L-BFGS, standardised, penalty 1e-3); depth-2 gradient-boosted trees for win (150 trees,
  learning rate 0.05, minimum leaf 500, half-row sampling); ridge and boosted regression on settlement P&L.
  scikit-learn is not installed, so the logistic and boosted models are written in numpy and scipy. The
  boosted model is not cross-checked against a reference library.
- Validation: rolling 3-hour test blocks after a 4-hour warm-up, training only on fills whose window had ended
  before the block began; pooled out-of-sample. Also the static 60/40 split.
- Filter economics: skip the lowest-scored fills at 10, 25 and 50%, with the threshold set to that quantile of
  the training scores. Random-skip control. Per-fill intervals are linearised and window-clustered (G - 1 df).
  Per-window figures are at our live fill rate (5.9 maker fills per 5-minute window, from 1.18 per open
  minute in the markout calibration), so each population fill counts as a Bernoulli thinning of our flow.
- AUC intervals: 1,000 window-bootstrap draws. "Within-price" AUC is the average AUC inside five quintiles
  of the implied win probability, which removes most of the price-level effect.

## Important: the win label is mostly price

The price rule alone has a win AUC of 0.90, above the trend (0.83), the logistic (0.86) and the boosted model
(0.86). A maker who buys at 0.9 wins about 92% of the time, and one who buys at 0.13 wins about 5%. Win AUC
therefore mostly measures price level. Judged within price quintiles, every scorer is near 0.57 (price rule
0.62, index-vs-K 0.59, trend 0.57, logistic 0.57, boosted 0.56). The economics below use settlement P&L, the
decision variable, and do not depend on this.

The P&L by implied-probability quintile in the primary band (pooled):

| implied quintile | fills | win rate | mean implied | settlement P&L, c/fill [95%] |
|---|---|---|---|---|
| 1 (0.10 to 0.17) | 39,003 | 5.3% | 0.13 | -7.1 [-11.2, -3.0] |
| 2 (0.17 to 0.26) | 36,510 | 13.8% | 0.21 | -6.2 [-12.9, +0.5] |
| 3 (0.26 to 0.75) | 40,607 | 46.5% | 0.48 | +0.3 [-2.3, +2.9] |
| 4 (0.75 to 0.84) | 40,458 | 79.3% | 0.79 | +2.0 [-7.0, +10.9] |
| 5 (0.84 to 0.90) | 39,545 | 92.6% | 0.87 | +7.0 [+1.0, +13.0] |

Makers on the longshot side lose and makers on the favourite side gain, a favourite-longshot pattern in the
market's own fills. Our live fills show the same direction (below), on small counts. This is the largest
effect in the data, and it is a quoting-side question, not a fill filter; see the recommendation.

## Results: primary band, pooled out-of-sample (196,123 fills, 128 windows)

Base settlement P&L: -0.69c per fill [-2.09, +0.71]; win rate 48%. Random skip: within +/-0.2c at 10% and 25%;
at 50% it is -0.16c [-0.32, -0.01], the one control interval that excludes zero. Random skipping has no true
effect, so this is chance, and it is a reason to read the other intervals as nominal.

| scorer | win AUC [95%] | within-price AUC | skip 10%: c/fill [95%] | skip 25%: c/fill [95%] | skip 25%: c/window at live rate [95%] |
|---|---|---|---|---|---|
| price rule | 0.90 [0.84, 0.95] | 0.62 | +0.62 [0.12, 1.12] | +1.74 [0.35, 3.14] | +13.4 [9.5, 17.4] |
| index-vs-K z rule | 0.89 [0.83, 0.94] | 0.59 | +0.24 [-0.25, 0.74] | +1.24 [-0.12, 2.59] | +11.9 [7.7, 16.1] |
| trend guard (quantile) | 0.83 [0.78, 0.88] | 0.57 | +0.99 [0.25, 1.74] | +1.73 [0.02, 3.45] | +10.4 [3.7, 17.2] |
| trend guard at -3c (skips 47%) | - | - | - | +3.24 [-0.69, 7.17] | +14.2 [4.1, 24.2] |
| logistic (full) | 0.86 [0.80, 0.92] | 0.57 | +2.00 [0.59, 3.41] | +3.54 [0.85, 6.24] | +18.7 [12.0, 25.3] |
| logistic (live features) | 0.86 [0.80, 0.92] | 0.57 | +1.62 [0.42, 2.83] | +3.00 [0.73, 5.26] | +17.3 [11.5, 23.1] |
| boosted (win) | 0.86 [0.79, 0.92] | 0.56 | +0.25 [0.04, 0.46] | +0.42 [-0.49, 1.33] | +6.9 [3.1, 10.6] |
| ridge (P&L) | 0.72 [0.65, 0.79] | 0.57 | +1.92 [-0.14, 3.98] | +2.93 [-0.48, 6.34] | +13.6 [6.0, 21.2] |
| boosted (P&L) | 0.71 [0.64, 0.78] | 0.54 | +0.17 [-0.34, 0.68] | +0.89 [-0.09, 1.87] | +4.6 [-0.2, 9.4] |
| random skip (control) | - | - | -0.02 [-0.09, 0.04] | +0.05 [-0.04, 0.13] | +1.1 [-0.6, 2.9] |

Paired differences (same fills, c per fill; 10% and 25% skip):

| comparison | 10% [95%] | 25% [95%] | 25%, c/window at live rate [95%] |
|---|---|---|---|
| logistic minus trend guard | +1.01 [-0.34, 2.35] | +1.81 [-0.09, 3.71] | +8.2 [2.9, 13.6] |
| logistic minus price rule | +1.38 [0.33, 2.43] | +1.80 [0.05, 3.55] | +5.2 [0.5, 9.9] |
| logistic minus index-vs-K rule | +1.75 [0.65, 2.85] | +2.31 [0.57, 4.04] | +6.8 [1.8, 11.7] |
| index-vs-K minus trend guard | -0.75 [-1.59, 0.10] | -0.49 [-1.96, 0.97] | +1.5 [-4.2, 7.2] |
| price rule minus trend guard | -0.37 [-1.09, 0.35] | +0.01 [-1.18, 1.19] | +3.0 [-2.2, 8.2] |
| boosted (win) minus trend guard | -0.74 [-1.43, -0.05] | -1.31 [-2.65, 0.01] | -3.6 [-8.7, 1.6] |
| ridge (P&L) minus trend guard | +0.93 [-1.11, 2.98] | +1.20 [-1.93, 4.32] | +3.2 [-4.2, 10.5] |

Per block at 25% skip (c per fill, by time block; test fills and windows in brackets):

| block (UTC, Dec 7) | logistic | trend guard | price rule | index-vs-K |
|---|---|---|---|---|
| 02:41 to 05:41 (57,754; 34) | +8.95 | +3.21 | +2.44 | +0.99 |
| 05:41 to 08:41 (4,841; 2) | +14.29 | +10.28 | +2.42 | +3.11 |
| 11:41 to 14:41 (7,816; 8) | +3.63 | +2.19 | +5.69 | +5.79 |
| 14:41 to 17:41 (49,533; 36) | -0.35 | +0.23 | +0.80 | +1.14 |
| 17:41 to 20:41 (54,886; 35) | +3.93 | +0.27 | +2.03 | +1.90 |
| 20:41 to 23:41 (21,293; 15) | -1.38 | +2.83 | +0.16 | -1.50 |

The logistic beats the trend guard in four of six blocks and loses in two (14:41 and 20:41). The trend guard
is positive in all six. The price and index rules are not consistently better than the trend guard.

Static 60/40 split (85,066 test fills, 55 windows; base -1.09c): logistic +0.92 [-1.02, 2.85] at 10% and
+1.80 [-2.30, 5.89] at 25%; price rule +1.30 [-0.76, 3.35] at 25%; index-vs-K +0.79 [-1.68, 3.25] at 25%;
trend guard at -3c +1.01 [-5.91, 7.92]. Win AUC: logistic 0.86, price 0.88, trend 0.79.

Wide band 0.0 to 0.4 (363,457 fills; base +0.10c): logistic +1.42 [0.38, 2.46] at 10% and +2.48 [0.39, 4.58]
at 25%; trend guard +0.89 [0.25, 1.54] and +1.92 [0.69, 3.14]; price rule +0.65 [0.22, 1.08] and +1.36
[-0.08, 2.80]; index-vs-K +0.42 [-0.02, 0.86] and +1.18 [-0.21, 2.58]. Logistic minus trend: +0.53 [-0.58, 1.63]
at 10% and +0.56 [-1.32, 2.44] at 25%.

## What drives the models

- Logistic standardised coefficients, same sign in all six blocks: index-vs-K in z units +4.0; index-vs-K in
  bp -1.8 (collinear with z: together they encode index-vs-K scaled by recent volatility); spot 30 s -0.8;
  venue trend 30 s +0.7; venue trend 60 s +0.5; signed stream flow 30 s -0.5; venue trend 5 s -0.4.
- Boosted permutation importance (AUC drop): index-vs-K in z units +0.21, positive in all six blocks; index
  in bp +0.06 (five blocks); venue trend 60 s +0.01 (five blocks). Other features are near zero and unstable.
  Rank agreement across blocks is low (Spearman 0.15), so apart from index-vs-K the ranking changes by block.

## Our live fills (frozen model, 76 in-band fills, 15 windows; base +0.34c, win rate 52%)

The frozen models were trained only on population windows that ended before the first live window (15:40 UTC
Dec 7), so every live fill is out of sample. Live features only.

| scorer | win AUC [95%] | within-price AUC | skip 25%: c/fill [95%] |
|---|---|---|---|
| price rule | 0.93 [0.76, 1.00] | 0.69 | +3.95 [1.00, 6.91] |
| index-vs-K z rule | 0.90 [0.66, 1.00] | 0.53 | +3.60 [-2.74, 9.95] |
| logistic (live) | 0.86 [0.57, 1.00] | 0.46 | +1.55 [-13.6, 16.7] |
| boosted (win, live) | 0.82 [0.50, 1.00] | 0.29 | -0.52 [-11.1, 10.1] |
| trend guard (quantile) | 0.74 [0.51, 0.92] | 0.39 | -1.96 [-10.8, 6.9] |
| trend guard at -3c (skips 42%) | - | - | -1.46 [-17.2, 14.2] |

Paired at 25% skip: index-vs-K minus trend +5.6 [+0.5, +10.7]; price rule minus trend +5.9 [-2.0, +13.9];
logistic minus trend +3.5 [-4.9, +11.9]. Live P&L by implied probability (all 82 settled core-complete live
fills): below 0.25, 30 fills at -4.5c; 0.25 to 0.5, 6 fills at -7.2c; 0.5 to 0.75, 8 fills at +7.6c; above
0.75, 38 fills at +4.3c. The same favourite-longshot direction as the population, on small counts.

Check of our labels: the settlement computed here matches the app's own settle mark in sign on all 72 fills
where both exist (within 0.5c on all 72); the 30 s markout is within 1c of the app's mark on 96% of 73 fills.

## Caveats

- Population is not our flow. It is every taker-initiated fill, at any queue position. Our fills are the ones
  that were hit at our place in the queue, so the adverse-selection mix differs. The live within-price trend
  AUC (0.39) disagrees with the population (0.57). Economics here are fill removal (the skipped fill's P&L is
  removed), not a backtest with replacement quotes.
- The win label is price-confounded (above). Win AUC comparisons between scorers mostly compare how each ranks
  price level; use the P&L economics.
- Thin evidence: 128 test windows in six blocks, with about 1.3 trading days of book data. Window-clustered
  intervals are wide. About ten scorers at three skip rates in two bands give many comparisons; no
  correction is applied, so read the 95% intervals as nominal.
- The trend guard needs 60 s of history, so fills in the first minute of a window are excluded for every model
  and for the rule. The earlier 120 s version dropped the first two minutes; the 120 s term was removed.
- The live check has 76 fills in 15 windows; its intervals are about +/-10c per fill.
- The 5.9 fills per window scaling assumes our live rate from the markout calibration (1.18 per open minute).
- Our own maker fills and prints are in the population and the flow features (a small share).

## Reproduce

`uv run python scripts/fill_outcome_model.py` writes `reports/fill_outcome_model.json`. Run it under
`nice -n 15` while the live app is running. The run in this write-up is that command with the output
written to a scratch file and then copied to `reports/`.
