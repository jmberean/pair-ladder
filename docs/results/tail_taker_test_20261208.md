# Tail taker test: calibrated selective taking in the last 60 s (BTC 5m, Polymarket US)

Run: `uv run python scripts/tail_taker_test.py` (writes `reports/tail_taker_test.json`). Research only: no orders, no network, nothing written under `data/`.

**Verdict: FAIL.** Stage A fails: the two lower price bins (where most Stage B trades sit) do not have a conservative win rate above their price cap, and the calibrator does not beat raw p_model at 95% out of sample. Stage B meets the letter of its rule (30 fills, mean +5.3c) but on 30 fills with no losses, which says nothing yet: the Clopper-Pearson lower bound on the win rate (88%) is below the mean price paid (94.7c).

## Fee

One-contract taker fee is $0.00 for any price at or below 0.0780 and at or above 0.9220 (analytic boundary 0.07803 and 0.92197; checked on a 0.0001 grid). Both trade bands, [0.93, 0.99] and [0.01, 0.07], lie inside. The fee is rounded per order, so the zero-fee size is small away from 0.99: 1 contract per order at 0.93 and 0.95, 2 at 0.97, 3 at 0.98, 7 at 0.99. Splitting into single-contract orders would keep each at $0.00 if the venue rounds per order (VERIFY on the venue).

## Data and model

Samples: BTC 5m, 4,293 windows, Nov 21 to Dec 6 22:00 UTC (the cached official settlement series ends there). p_model is the blend_fit construction: discrete 60-print grid, K as stamped, EWMA sigma (5 s returns, 300 s half-life, clipped to 0.3 to 5 bp), s_e 0.3 bp, prints up to the second only. One row per window and second with 5 to 60 s left, 240,408 rows.

Look-ahead caveat: the official prints come from a two-sided reconstruction (`model/index_recon.py`), so they use averages published after the decision second. A one-hour-history causal reconstruction differs from it by 0.46 bp sd on the current print (p95 1.04 bp, 250 windows). The 60-print average is identical (0.0001 bp), so the settlement average is not affected, but the individual prints are. The 0.297 bp proxy-noise run below is the live-like check for this.

## Stage A: calibration, out of sample

Walk-forward by UTC day: 5 warm-up days, refit daily, scored on the next day (11 test days, 3,132 windows, 175,392 seconds). Beta calibration: logit p = c + a ln p - b ln(1 - p), a, b >= 0. Venn-Abers: isotonic on the calibration days, the test point added under each label, giving [p0, p1]; the conservative Up probability is p0 and Down is 1 - p1.

Log-loss (clip 1e-12). Difference from raw, window-clustered 95% interval:

| Run | Raw | Beta | Venn-Abers |
|---|---|---|---|
| Official prints (main) | 0.07274 | 0.07198 (−0.00076 [−0.00196, +0.00045]) | 0.07180 (−0.00093 [−0.00202, +0.00016]) |
| Proxy noise, 0.297 bp (slow 0.22 + fast 0.20) | 0.07798 | 0.07775 (−0.00023 [−0.00121, +0.00076]) | 0.07644 (−0.00154 [−0.00280, −0.00028]) |
| Proxy noise, iid 0.297 bp (stress) | 0.07353 | 0.07223 (−0.00130 [−0.00255, −0.00005]) | 0.07224 (−0.00129 [−0.00246, −0.00013]) |
| 15 min windows (1,044 OOS windows) | 0.04580 | 0.04634 (+0.00054) | 0.04629 (+0.00049 [−0.00117, +0.00214]) |

The calibrators improve the point estimates on 5m. The official-prints interval for Venn-Abers just crosses zero (upper +0.00016), and under live-like proxy noise the Venn-Abers improvement is significant. On 15m they do not help. Beta fold parameters across the 11 folds: a from 1.0 to 1.3, b from 1.0 to 1.3, c from −0.1 to 0.4 (the late folds have c below zero).

Tail win rates, 5m official prints, Venn-Abers conservative bound. Predicted bin for each side; first hit per window and side (the earliest second in the bin); Clopper-Pearson 95%:

| Bin | Price cap paid | Windows | Win rate | 95% CP | Mean bound | Lower bound above cap |
|---|---|---|---|---|---|---|
| [0.93, 0.97) | 0.965 | 1,330 | 0.947 | [0.934, 0.959] | 0.950 | no |
| [0.97, 0.99) | 0.985 | 1,682 | 0.984 | [0.977, 0.989] | 0.978 | no |
| [0.99, 0.995) | 0.990 | 1,252 | 0.998 | [0.993, 0.9995] | 0.993 | yes |
| [0.995, 1] | 0.990 | 3,100 | 0.998 | [0.996, 0.999] | 0.998 | yes |

The price cap is min(0.99, upper − 0.005). The table pools the Up and Down sides, each checked in its own predicted bin. With 0.297 bp proxy noise the [0.99, 0.995) lower bound drops to 0.989 (fails at the 0.99 cap), and the [0.995, 1] bound stays at 0.993 (passes). Triggers (window, side, bin first hits): 7,364 in total, 4,352 in the two passing bins.

Losses of the side with p >= 0.995, per window (first second in 5 to 60 s): raw p_model 5 of 3,101 (0.16%, CP 0.05% to 0.38%); Venn-Abers conservative 6 of 3,096 (0.19%, CP 0.07% to 0.42%). With 0.297 bp proxy noise: 12 of 3,104 (0.39%).

## Stage B: replay on books (Dec 6 18:50 to Dec 8)

Calibrator: Venn-Abers on all 5m samples from days before Dec 6 (15 days, 225,680 seconds). Applied to the live-style p_model from `analytics/tape.load_tape` (live proxy prints, 20 ms nowcast, `strategy/live/fair.py`, sigma floor 0.3 and cap 20 bp, s_e 0.7 bp). Differences from Stage A: different index source (live proxy and nowcast, causal, not the two-sided reconstruction), a higher sigma cap, larger s_e, and feed gaps.

Feed gaps. `load_tape` takes the last nowcast with no age limit, and the Dec 6 19:00 to 22:00 hour has only about 40 s of nowcast (the proxy has 71 prints). Without a limit the window at 20:00 gets an index from an hour earlier and a z near −37. The replay therefore counts a second only if p_model is finite and the nowcast it used is at most 2 s old. Result: 154 eligible windows of 157 clean (141 on Dec 7, 13 on Dec 8; none on Dec 6), with the sparse Dec 7 06:00 to 14:00 hours excluded. Live z matches the official z distribution on the eligible seconds (73% of seconds with |z| above 3, both). The live-versus-official comparison on the same windows cannot be made: the official series ends at Dec 6 22:00, where the live feed is already valid.

Rule: at each second with 5 to 60 s left, buy Up at the ask in [0.93, 0.99] when p0 − ask >= edge, or buy Down at 1 − bid for a bid in [0.01, 0.07] when bid − p1 >= edge, fee $0.00 (checked with `ledger/fees.py`). First trigger per window and side, one attempt, no retry. Fill if the book frame at send + L still shows the price or better with size at least 1. P&L at settlement, no fee. Primary: edge 0.010, L = 65 ms (edge chosen before the results).

| Edge / L | Attempts | Fills | Fill rate | P&L per contract (95% window-clustered) | P&L per window (154 windows) | $/day at 1 contract | Losses |
|---|---|---|---|---|---|---|---|
| 0.005 / 65 ms | 43 | 36 | 84% | +4.75c [+4.21, +5.29] | +1.11c | 3.20 | 0 |
| 0.010 / 65 ms (primary) | 35 | 30 | 86% | +5.33c [+4.86, +5.80] | +1.04c [+0.69, +1.39] | 2.99 | 0 |
| 0.015 / 65 ms | 30 | 24 | 80% | +5.79c [+5.39, +6.20] | +0.90c | 2.60 | 0 |
| 0.005 / 150 ms | 43 | 26 | 60% | +4.73c | +0.80c | 2.30 | 0 |
| 0.010 / 150 ms | 35 | 20 | 57% | +5.40c | +0.70c | 2.02 | 0 |
| 0.015 / 150 ms | 30 | 17 | 57% | +5.65c | +0.62c | 1.80 | 0 |

Losses: none. The smallest fill was a +1c win at 0.005 and +2c at 0.010. Win rate among fills is 30 of 30 at the primary; the Clopper-Pearson 95% interval for it is [88%, 100%] against a mean price of 94.7c. Mean conservative bound on the fills is 96.7c, so the realised wins are consistent with the bound, but 30 fills cannot separate a 1 to 2c edge from zero. The window-clustered t intervals are narrow only because nothing lost; they are not evidence of an edge. Per-window dollars assume the 154 eligible windows represent the 288 windows a day. Mean fill price is 0.94 to 0.95, where a fee-free order is one contract (two at 0.97). The 7-contract fee-free size applies only at 0.99 and is not used.

## Pass/fail

| Part | Criterion | Result |
|---|---|---|
| A, bins | Lower bound above price cap in traded bins | Fail in [0.93, 0.97) and [0.97, 0.99); pass in [0.99, 0.995) and [0.995, 1] |
| A, triggers | at least 500 | Pass (7,364) |
| A, calibrator | beats raw out of sample (95%) | Fail on official prints (Venn-Abers upper +0.00016); pass under proxy noise |
| B, letter | mean at least +0.25c, window-clustered lower bound above +0.05c, fill rate at least 25% | Pass (+5.33c, lower +4.86c, 86%) on 30 fills |

Overall: fail on Stage A. Stage B clears the numbers but is too thin to count, and it trades in the bins Stage A rejects.

## Bugs and gaps for the lead (not fixed; outside the files I own)

1. `analytics/tape.py` `_model_grid` takes `nowcast.asof` with no staleness limit, so a feed gap silently feeds a stale index into p_model (z near −37 on Dec 6 20:00). Needs an age check.
2. Live feed gaps: nowcast Dec 6 19:00 to 22:00 (about 40 s), proxy Dec 6 19:00 to 22:00 and Dec 7 06:00 to 14:00 (about 100 prints an hour). `docs/results/blend_fit_btc5m.md` and any live-style analysis should exclude these hours.
3. `model/blend_fit.py` p_model uses the two-sided reconstruction, so its look-ahead is not visible in the log loss (0.46 bp on single prints, see above). Causal calibration needs a causal index.
4. The official settlement series is cached only to Dec 6 22:00, so there is no live-versus-official p_model check on later days. Fetching it needs the network.
5. Book data starts Dec 6 17:26, not 18:50; the replay starts at 18:50 as briefed. `load_tape` dropped 110 of the 267 windows with book data (Dec 6: 37, Dec 7: 70, Dec 8: 3): missing K 26, no frames 26, frames not covering the window or with a gap over 5 s 31, within 15 minutes after a venue-wide gap 25, book open for under 95% of frames 2. Only the 157 clean windows were replayed.
