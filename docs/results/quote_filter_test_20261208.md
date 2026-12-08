# Quote filter test: when not to quote, and when to quote (BTC 5m, Dec 8 2026)

Research only. Script `scripts/quote_filter_test.py`, full numbers `reports/quote_filter_test.json`.
No orders, no network, no writes under data/. The model does not predict price.

## Question

Does a "when not to quote" filter turn a passive BTC 5m maker from losing to break-even or
better? Does a "when to quote" rule find moments that earn? Motivation: in the Dec 7 live run,
fills within 0.5 s of posting averaged -10.8c per contract at 30 s, against -0.7c for the rest.

## Data

- Windows: 225 BTC 5m windows from Dec 6 19:04 to Dec 7 22:00 UTC. Earlier windows have no
  Coinbase trades; Dec 7 22:00 onward has no Time & Sales. 52 of the 225 windows have no OPEN
  book frames at all (recorder or market-state gap), so they contribute no candidates. 169 windows
  have candidates.
- Candidates: a 1 s grid, from 5 s after open to 60 s before close, with the touch mid in the band
  |mid - 0.5| <= 0.4 (primary) or 0.2 to 0.4 (secondary). Each grid point gives a bid at the best
  bid and an ask at the best ask. Primary band: 49,280 candidates (24,640 each side), 19,417 filled
  under the half-credit model (39%).
- Walk-forward test: 6 hours warm-up, then 2-hour test blocks. Training uses only windows that
  ended before the block. 9 of the 11 blocks had candidates. Test set: 171 windows, 43,340
  placements (primary band).

## Method (as the brief, plus notes)

- Lifecycle: each candidate lives until the touch on its side moves (cancel decided on that frame,
  lands 65 ms later), 10 s pass, or 60 s before close. Fills use the calibrated queue model from
  `scripts/calibrate_fill_model.py` (35 ms to live). Primary: half credit; strict also reported.
- Outcome P&L (cents per contract): side x (mid at fill + 30 s - price) if filled, else 0.
  Settlement P&L is the robustness check.
- Features are known at placement only (frames, T&S, stream and Coinbase trades up to the
  placement time). 26 features: spread, touch and deep sizes, imbalance, mid changes over 0.25 to
  5 s, touch changes, own-level size changes, T&S and stream volume and flow, Coinbase move,
  time since a 2c jump, seconds to close, |mid - 0.5|, seconds since open, side.
- Models: logistic regression of "bad fill" (filled and worse than -1c), with its threshold chosen
  to maximise training P&L; a depth-2 gradient boosting regressor of expected P&L (skip if below
  0). scikit-learn is not in this project's environment, so the boosting is a small numpy
  implementation (150 trees, learning rate 0.05, 200-row leaves, 80% row subsampling).
- Two accountings. "All placements" counts every grid candidate (spec). "Episodes" counts one
  live quote per side, with the live 1.5 s requote cooldown: a candidate counts only if no earlier
  placement on that side is still live. The episode view is the realistic one; the per-window
  totals in the all-placements view are inflated by overlapping candidates.

## Sanity checks

- Baseline 30 s markout: -0.84c per fill (window-clustered 95% CI -1.05 to -0.63), 39% fill rate.
  Live Dec 7 fills averaged -3.35c. The simulation is about four times milder than live.
- Instant fills (<= 0.5 s): 15,320 fills, -0.90c. Later fills: 4,097, -0.61c. The simulation
  barely separates them. Live: -10.75c against -0.68c. **The instant-fill adverse selection we
  saw live is not reproduced by this simulation**, so the test cannot show that the filter fixes
  it.

## Results (test set, primary band 0.0 to 0.4, half credit)

Per window = sum of P&L over the window's placements, in cents. Difference = filtered minus
baseline, per window, with a window-clustered t interval (G - 1 df).

| Policy | Accounting | Placements kept | Fills per window (base -> kept) | P&L/window base -> filtered | Diff/window [95%] | P&L per placement base -> kept | P&L per fill base -> kept |
|---|---|---|---|---|---|---|---|
| No filter | all | 43,340 | 101.3 | -86.98 | - | -0.34 | -0.86 |
| Logistic p(bad) | all | 15.5% | 101.3 -> 8.6 | -8.15 | +78.8 [+55.8, +101.8] | -0.34 -> -0.21 [-0.45, +0.04] | -0.86 -> -0.95 |
| Logistic p(bad) | episodes | 15.6% | 51.1 -> 4.4 | -5.65 | +40.6 [+25.1, +56.2] | -0.36 -> -0.28 | -0.91 -> -1.28 |
| GBR (skip if E[P&L] < 0) | all | 30.4% | 101.3 -> 28.9 | -37.42 | +49.6 [+13.1, +86.0] | -0.34 -> -0.49 | -0.86 -> -1.30 |
| GBR | episodes | 30.2% | 51.1 -> 14.9 | -24.53 | +21.8 [+2.4, +41.2] | -0.36 -> -0.64 | -0.91 -> -1.65 |
| Best moments, top 10% | all | 10.6% | 101.3 -> 10.0 | -13.06 | +73.9 [+49.7, +98.1] | -0.34 -> -0.48 | -0.86 -> -1.31 |
| Best moments, top 25% | all | 25.4% | 101.3 -> 24.1 | -30.42 | +56.6 [+23.3, +89.9] | -0.34 -> -0.47 | -0.86 -> -1.26 |

Reading: the per-window gains are mostly a volume effect. Skipping placements removes exposure,
and on average those placements lost. Per placement, only the logistic filter moves toward zero
(-0.21c kept against -0.34c baseline), and its interval includes zero. Its kept fills still lose
about 0.95c each. The GBR and the top-decile rule keep worse placements than they skip.

Strict credit gives the same picture (logistic per placement -0.19c against -0.34c; GBR -0.44c).
The 0.2 to 0.4 band gives the same sign: logistic -0.20c against -0.33c; GBR -0.50c.

### Decile table (GBR prediction, out of sample, primary)

| Decile | Placements | Mean predicted | P&L per placement [95%] |
|---|---|---|---|
| 1 (lowest) | 4,334 | -2.02 | -0.21 [-1.11, +0.69] |
| 5 | 4,334 | -0.40 | -0.19 [-0.54, +0.15] |
| 10 (top) | 4,334 | +1.20 | -0.55 [-1.24, +0.14] |

The top decile does not earn, and the slope is negative. The intervals overlap everywhere, so
this is "no detectable ranking", not evidence that the model is inverted. Diagnostic: in-sample
rank correlation of prediction with realised P&L is +0.07 to +0.20, out of sample it is about
zero and changes sign from block to block. No single feature ranks realised P&L (|Spearman| under
0.02).

### Join the touch vs one tick inside (spread of 2c or more, same fill model)

| Placements | Join: fill rate, P&L per placement | One tick inside: fill rate, P&L per placement | Diff/window [95%] |
|---|---|---|---|
| All placements with spread >= 2c (5,954) | 0.24, -0.29 | 0.50, -0.31 | -0.60 [-9.5, +8.3] |
| Top 10% moments (703) | 0.21, -0.36 | 0.49, -0.46 | -0.40 [-4.4, +3.6] |
| Top 25% moments (1,512) | 0.22, -0.53 | 0.49, -0.63 | -0.94 [-6.3, +4.4] |

Stepping inside doubles the fill rate but earns no more per placement. Inside is not better than
joining in these moments.

### Most important features

- GBR permutation (rise in test error): own-side deep size (levels 2 and 3), |mid - 0.5|,
  own-side touch size, imbalance, own-level size change over 0.5 s. Small, and not stable out of
  sample.
- Logistic (full-sample, in-sample, for direction only): side-normalised imbalance -0.32,
  spread -0.25 (wider spreads, fewer bad fills), T&S volume over 5 s +0.09.

## Caveats

- The simulated adverse selection is about a quarter of the live figure, and does not show the
  instant-fill effect. Any live conclusion needs the live app's own fills, not this test.
- T&S volume is published the next day, so the live app cannot use it; the stream is incomplete
  (57 to 68% of volume). The T&S feature importance is small, so the conclusion does not hinge on
  it, but a live version would need the stream.
- Three stream trade files could not be read yet (still being written). Their flow features are
  missing for those periods.
- The 52 windows with no open book frames dilute per-window levels equally in both arms.
- The walk-forward covers about 21 hours (Dec 7). The Dec 6 evening is only training data.
- Live app differences: it keeps a quote someone improved on (chase_touch false), while this
  test cancels on any touch move, as the brief specified.

## Verdict

No "when not to quote" filter turns this maker to break-even in the simulation. The logistic filter
cuts the per-window loss by quoting far less (15% of placements), and its kept placements are only
nominally better (-0.21c against -0.34c, the interval includes zero). The GBR and the best-moments
rules show no edge per placement. Stepping one tick inside doubles the fill rate and earns nothing
extra. Because the simulation does not reproduce the live instant-fill loss, this test cannot say
whether a filter would fix the live problem.
