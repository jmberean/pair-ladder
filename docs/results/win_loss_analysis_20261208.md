# Win/loss analysis of the live maker fills, Dec 7 to Dec 8 (2026-12-08)

Script: `scripts/win_loss_analysis.py`. Output: `reports/win_loss_analysis.json`. Read-only on `data/`.
Run: `uv run python scripts/win_loss_analysis.py --until 1796701920` (cutoff 2026-12-08 03:52:00 UTC).
The cutoff is pinned because the live run kept writing; every window that ended by the cutoff is
included, and the 03:50 to 03:55 window is not. Bootstrap: 2,000 window-clustered draws.

## Scope and what counts

- 132 fill records: 126 maker fills (non-ghost), 3 ghosts (kill switch 9, excluded from maker figures,
  +$0.89 in the app's window totals), 3 taker flatten exits (4 contracts, excluded).
- 124 maker fills have private-frame timing and form the feature analysis. 2 estimated-time fills stay
  in the KPI settlement totals only.
- Outcomes: 30 s and 5 s markouts (mid at t+h), and settlement. "Settle" is the settlement value
  (1 if Up won) for 106 fills; for 20 fills in three windows stopped and flattened before settlement it
  is the value at the flatten price. Those 20 fills are the flatten-closed windows: 17:45 (run 18009),
  17:50 (19848) and 16:20 (8647). Their close-out P&L is real, but it is not a settlement outcome.
- Window P&L reconciles to the app's own `window_result` rows exactly (max gap $0.00 over 29 windows,
  with ghosts included).
- Config changed during the period (theta 0.5 to 1.5 and min requote 200 to 1500 ms from run 2854;
  band hysteresis from run 18009; pauses off in run 40866; shorts on from run 2854). Pooled numbers mix
  these, and the run table shows each run separately.

## KPI (maker, non-ghost; cents per contract, window-clustered 95% t interval)

| block | fills | windows | 1 s | 5 s | 30 s | settle | settle USD |
|---|---|---|---|---|---|---|---|
| 2854 (Dec 7 15:36) | 4 | 2 | 2.1 | 3.0 | 5.3 | -20.8 (too wide) | -0.83 |
| 8647 (16:17) | 6 | 2 | -1.4 | -4.6 | -1.3 | -3.2 | -0.19 |
| 18009 (17:28) | 46 | 4 | 0.7 [0.0, 1.4] | 1.0 [0.2, 1.8] | -5.7 [-21, 10] | -1.3 [-12, 9] | -0.58 |
| 19848 (17:48) | 11 | 1 | 0.4 | 2.1 | 1.2 | 2.5 | 0.28 |
| 40866 (22:38) | 2 | 1 | 3.5 | 0.8 | 3.0 | 2.0 | 0.04 |
| 51490 (Dec 8 00:27) | 19 | 4 | 0.1 [-0.8, 1.0] | 0.5 [-2.5, 3.5] | 2.2 [-1.3, 5.7] | 1.3 [-8.4, 11] | 0.23 |
| 66676 (03:16) | 20 | 2 | 0.9 [-3.1, 5.0] | -1.2 [-16, 14] | 1.0 [-35, 37] | 3.9 [-9, 17] | 0.78 |
| 68280 (03:39) | 18 | 2 | 0.3 [-6.7, 7.4] | 1.3 [-20, 23] | -0.3 [-18, 17] | -0.3 [-6.6, 6.1] | -0.05 |
| **All** | **126** | **18** | **0.56 [0.2, 0.9]** | **0.5 [-0.5, 1.5]** | **-1.5 [-6.4, 3.5]** | **-0.3 [-3.5, 3.0]** | **-0.32** |
| Dec 7 | 69 | 10 | 0.6 [0.1, 1.2] | 0.8 [-0.5, 2.1] | -3.3 [-11, 4.8] | -1.9 [-7.4, 3.7] | -1.28 |
| Dec 8 | 57 | 8 | 0.5 [-0.1, 1.1] | 0.1 [-1.6, 1.9] | 0.9 [-1.3, 3.2] | 1.7 [-1.1, 4.6] | +0.96 |

Run totals agree with `notes.md` where it has them (8647 -0.19, 19848 +0.28, 40866 +0.04, 51490 +0.23,
66676 +0.78). 18009 is -0.58 here against -0.63 cash in notes; the app's own window row showed -0.32
because it has no row for the flattened 17:45 window. The three ghosts add +$0.89, so the total with
them is +$0.57.

The 1 s markout is positive (+0.56c, CI [0.2, 0.9]), and the 30 s and settlement figures are not.
The 30 s markout agrees in sign with the settlement outcome on 77 of 116 fills (66%), so it is a weak
proxy for what the window pays.

## Win vs loss: what separates them

Labels: winner = 30 s markout > 0 (W30) or settlement > 0 (Ws); losers < 0. AUC = P(winner's value
above loser's); CI from the window bootstrap; q = Benjamini-Hochberg over the 58 AUC tests
(29 features, two labels). The BH family is the honest denominator for the search.

| feature (aligned: + = with us) | Ws AUC [CI] | Ws q | W30 AUC | W30 q | Dec 7 / Dec 8 (Ws) | without 17:35 (Ws) |
|---|---|---|---|---|---|---|
| 60 s venue trend, with us (n 92) | 0.82 [0.65, 0.96] | <0.001 | 0.69 [0.59, 0.79] | <0.001 | 0.75 / 0.87 | 0.90 |
| index vs K, with us | 0.88 [0.71, 0.98] | 0.015 | 0.66 | 0.015 | 0.87 / 0.89 | 0.85 |
| spot move 1 s, with us | 0.60 [0.49, 0.73] | 0.27 | 0.60 | 0.27 | 0.54 / 0.69 | 0.62 |
| tape flow 1 s, with us | 0.35 [0.23, 0.49] | 0.27 | 0.36 | 0.27 | 0.38 / 0.30 | (5 s: 0.40) |
| queue ahead at quote | 0.58 [0.48, 0.69] | 0.31 | 0.60 | 0.27 | 0.63 / 0.53 | n/a |
| instant fill (< 0.5 s) | 0.56 [0.47, 0.65] | 0.42 | 0.52 | 0.82 | Dec 7 -10.9c at 30 s (n 17) | 0.56 |

Findings, strongest first:

1. **The 60 s venue trend is the best signal.** Fills where the venue mid had moved our way over the prior
   60 s won; fills where it had moved against us lost. Both days agree, and it survives the BH correction at either label.
   The rank correlation is weaker (0.28 with settlement, interval [-0.06, 0.60], n 92), so the separation
   is clearer in sign than in size.
2. **Index vs K at fill time predicts the settlement sign** (AUC 0.88; the sign agrees on 106 of 124
   fills, 85%). This is largely the window's state at fill time, so it does not mean the markout can see it:
   the 30 s markout is near zero for these fills.
3. **Tape flow with us is negative** (AUC 0.35 at 1 s and 0.37 at 5 s), with our own prints removed (same
   result, so the sign is not our own fills in the tape). The effect is smaller without 17:35 and does not
   survive BH at the feature level (q 0.27). Sign convention: `taker_buys_up`, not checked against the
   venue's print definition.
4. **The Dec 7 instant-fill loss is one window.** Instant fills (< 0.5 s) lost 10.9c at 30 s on Dec 7, the
   figure in the brief. That is six instant fills in the 17:35 window (25 fills, -$1.22). Without it, instant
   fills show no difference (27 fills at +1.5c at 30 s against +1.1c for the rest). Dec 8 instant fills
   were slightly positive. Not a finding.
5. **Not supported:** cancel race (28% of fills; m30 -2.0c [-8.2, 4.2]), a 2c venue jump before the quote or
   the fill (AUC about 0.5), 30 s and 60 s range, hour of day, side, opening vs closing, time left, model
   edge at fill (AUC 0.57, q 0.31).

The model's fair value is calibrated on these fills (AUC 0.90 for the Up outcome; realised frequencies
match its bins). Its edge at fill does not separate winners from losers (AUC 0.57). On the 58 fills
where index vs K was on the wrong side, the median model edge was still +2.1c, yet they settled at
-7.4c on average, a gap of about 9c, or 2.6 standard errors on this sample (per-fill SD 28c). Either
quotes were stale on the wrong side, or the model underweights index vs K at these moments. This needs
the quote-timing check below before anyone acts on it.

## Window level

18 windows with maker fills: 11 positive, total -$0.32 (maker, flatten-valued where closed). Best two
+$1.28, worst two -$2.01. The worst window, 17:35 on Dec 7 (run 18009), lost $1.22 on 25 fills with an
88c mid range (second largest, after a one-fill 96c window), net move +33c, and peak inventory of 4
contracts (the largest). On the app's own window rows the Dec 7 total is -$0.15 with ghosts, so this
window is larger than the whole day on that basis; on our maker total (-$1.28) it is 95% of the loss.

Mid range against window P&L: Spearman -0.33 (p 0.20). Trend against chop: +0.31 (p 0.23). Peak
inventory: +0.02. None is significant with 18 windows. The window level does not add a rule.

## Candidate rules (on the same 124 fills; removed fills settle at the stated cents per contract)

Each rule removes the fills it fires on. This approximates a quote that would have been pulled at the
same moment. It ignores replacement fills and the quotes that would have been placed instead, so it is a
fill-removal estimate, not a backtest.

| rule | fired / kept | removed vs kept (c/contract) | dUSD [95% CI] | q (5 rules) | Dec 7 / Dec 8 dUSD | without 17:35 |
|---|---|---|---|---|---|---|
| R1 no fill on wrong side of K (index vs K, against us) | 58 / 66 | -7.4 vs +6.3 | +4.3 [-3.3, 10.4] | 0.22 | +3.9 / +0.4 | +3.1 |
| R2 no fill after spot moved >= 1 bp against us in last 1 s | 77 / 47 | -4.4 vs +6.8 | +3.4 [-0.3, 7.2] | 0.19 | +3.0 / +0.4 | +2.2 |
| R3 no fill against a 60 s venue trend of >= 3c | 44 / 80 | -6.0 vs +3.1 | +2.7 [-0.5, 6.2] | 0.19 | +0.9 / +1.7 | +3.1 |
| R4 no fill when the 5 s tape flow is with us (own prints removed) | 45 / 79 | -12.0 vs +6.7 | +5.4 [+1.5, +10.5] | 0.03 | +2.1 / +3.4 | +3.6 |
| R5 control: no fill within 0.5 s of quote | 33 / 91 | +9.0 vs -3.4 | -2.9 [-7.4, +1.1] | 0.22 | +0.1 / -3.0 | -2.3 |
| union of R1 to R4 (overlap check) | 104 / 20 | -2.8 vs +13.8 | +2.9 [-1.7, +7.5] | - | +3.5 / -0.5 | +1.4 |

How much to trust them:

- **R3 and R1 are the most robust in their features** (trend and index vs K survive BH and the
  without-17:35 check), but their rule-level gains are +$2.7 and +$4.3 with intervals that include zero.
  Worth testing as a quote filter, not yet trusted.
- **R4 has the largest gain and the most even day split**, and it holds without the worst window. But it
  was picked from the feature table, and at the feature level it does not survive BH (q 0.27). Its own
  rule-level q (0.03) is over five rules and ignores that selection. Treat it as the best lead, not a
  result, until the sign convention is checked.
- **R2 overlaps R1 and R3 heavily** (the union fires on 104 of 124 fills and keeps only 20). They are
  variants of one idea: do not fill into a move that is already going against us. Test one, not all.
- **R5 (instant) is refuted** by the date split and the leave-out check.

Selection and overfitting: the rules were written from the feature table, which was itself searched over
29 features and two labels. The thresholds are round numbers chosen before the rules were evaluated, not
tuned, but the sample is 124 fills in 18 windows. A rule that looks like a 4 to 5c gain on this sample
could easily be 0 on the next. The two day splits point the same way for R1 to R4, which is the best
evidence available here, and it is still small: 69 and 57 fills.

## Quoting behaviour: possible bugs and bad settings

- **Quotes sit behind the touch by design.** Of 658 placed orders with a recorded touch, the median was 3c
  behind it; 28 (4%) were at or inside. Fill rate is 32% at the touch (n 28), 35% at 1c, 16.5% at 2 to 3c,
  and 14% at 4c and more. Fills mostly come from the market trading through our price, which is the
  adverse-selection mechanism. Confirm this is intended: it is the h half-width from the model.
- **Quote churn is high.** 593 cancels, 421 of them requotes; 40% of requote cancels came within 1 s of the
  placement; median quote life 1.2 s.
- **Fills on the wrong side of K.** 58 of 124 fills had index vs K against us at fill time. Quotes did not
  come off fast enough after the index crossed K, or the model lagged it. Run 66676's report shows requote
  after a spot move at p50 108 ms and p95 1.0 s. A quote-level audit of the decision log (about 10k
  decisions, one a second, with `wants`, `own`, `venue` and `k`) would size this directly: how many
  seconds a resting quote stood on the wrong side of K after the index crossed. This is the cheapest check that can decide whether
  R1 is a quoting-speed problem.
- **The markout breaker fires on noise at this size.** It trips when the mean 5 s markout over 20 fills falls
  below -1c. The 5 s markout has SD 6.8c per fill, so the 20-fill mean has SE 1.5c; at the observed mean
  (+0.5c) it would trip about 16% of the time. It tripped once here (run 66676, 03:24 UTC, -1.2c over 20
  fills) and paused quoting for 15 minutes. Raise the threshold or lengthen the window before trusting it.
- **Flatten close-outs are missing from the app's window P&L.** A window stopped mid-way has no
  `window_result` row, so its fills and the flatten exit are left out. That understated run 18009 by about
  $0.26. Value these windows from the exit price (as done here) in the app's own totals.
- **Ghosts are in window totals only.** Three ghost fills add +$0.89 to the app's window rows; they are
  venue fills the app did not see, booked at assumed prices. Worth reconciling against the venue balance.
- **Cancel races are common but not the loss source here.** 35 of 124 fills (28%) had a cancel already
  sent. Their markouts are not worse (30 s -2.0c [-8.2, 4.2]).
- **Recorder gap.** `data/us/btc-5m/books/` stops at 2026-12-08 01:30:57 UTC. Later windows (runs 66676
  and 68280, 38 fills) use venue quotes from the decision log instead, about one a second. Restart the
  book recorder, or the range and jump features for the last two runs are only approximate.
- **Anomalies:** 100 k3_nowcast trips (the most frequent), 59 order lookups that returned 404, 6 reconcile
  stage errors, 3 position mismatches, 1 breaker, 8 flatten orders. Not analysed here.

## What would confirm or kill the leads

- **Quote-timing audit (cheap, now):** from the decision log, measure how long quotes rested on the wrong
  side of K after the index crossed. If it is seconds, R1 and R2 are a pull-speed problem and the fix is
  to pull, not to filter.
- **Fill-count needed:** a 5c per-contract difference between kept and removed fills, with the observed
  per-fill settlement SD of 32c, needs about 640 fills per group to be detected at 80% power (5% test).
  The live sample is 126 maker fills over about 12 quoting hours, so this is weeks of live trading. A
  paper A/B on the same books, with the rule on and off, gives more fills faster but paper fills are
  optimistic, so use it for direction only.
- **Replay test for R4:** check the tape's `taker_buys_up` convention against a recorded print sample, then
  replay R4 on the recorded books (not the live fills) across all recorded days.
- **Settlement, not markouts:** judge rules on settlement or on a 60 s-plus horizon. The 30 s markout
  agrees with the settlement sign only 66% of the time.

## Caveats

- Interval method: 18 windows. Cluster-t and bootstrap intervals are rough; p-values approximate.
- Feature values come from the fill record (as of detection, book fields may lag up to about 1 s) and the
  recorded book where it exists; the decision log stands in for the book after 01:31 UTC on Dec 8.
- Estimated-time fills (2) are excluded from every feature and the markouts; their settlement is in the KPI.
- No change to any file except the three owned outputs. `notes.md` and the plan's status table are not
  updated here; the lead should add a dated entry for the findings above.
