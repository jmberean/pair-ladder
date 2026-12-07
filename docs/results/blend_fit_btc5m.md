# Model-to-market blend, Polymarket US BTC 5m (plan 7.3)

Run 2026-12-06 with `uv run pl fit-blend --json reports/blend_fit_btc5m.json`.

**Result:** across all prices the model adds information. A weight near 0.5 beats the
market alone out of sample, and the model matters most in the last 60 s. Inside the band
where the live app quotes (|mid − 0.5| from 0.20 to 0.40), the model adds nothing
measurable. The plan's rule applies there ("If b1 is not reliably above 0 out of sample,
use the model only for the no-quote rules and center quotes on mid"), so `[live]
model_weight` goes from the 0.5 starting guess to **0.0**. The model still drives delta,
the half-spread's latency term, the delta/latency and late-zone rules, the risk limits
and the spot-shock check.

## Data

| Input | Source | Notes |
|---|---|---|
| Outcome, K | settled market records (`pl us-settle`) | 4,006 BTC 5m windows, Nov 21 22:00 to Dec 5 (15 UTC days) |
| Index, every second | rebuilt from the venue's rolling 60-print settlement average (`model/index_recon.py`) | 0.133 bp sd and 0.35 bp p99 against 9,990 real BRTI prints from Nov 30; the live streaming proxy is 0.297 bp |
| p_model | the live formula: discrete grid aligned by E5, stamped K, EWMA sigma (5 s returns, 300 s half-life, clipped 0.3 to 5 bp) | s_e fixed at 0.3 bp |
| p_mkt | median of the last 5 Time & Sales fill prices in the 10 s before t | fills sit at the bid or ask, so this is a noisy and slightly stale mid |

One sample per window per time-left bucket (285, 270, 240, 210, 180, 150, 120, 90, 60, 45,
30, 20 and 10 s), with at least one fill in the 10 s before: 50,727 samples. In the band:
11,994 samples from 3,816 windows.

The rolling average fixes the one-second prints up to a zero-mean pattern of period 60,
and a random-walk prior pins that pattern down. The rolling mean of the saved BRTI prints
equals the official series to within its $0.005 rounding on all 9,872 checkable
seconds. That confirms the E5 definition and makes those prints a true reference.

## Fits

`logit(p) = a + b1 logit(p_model) + b2 logit(p_mkt)`, and the live form
`expit(w logit(p_model) + (1 − w) logit(p_mkt))`. Intervals are 95%, from a bootstrap
over windows (400 replicates).

| Sample | w | a | b1 | b2 |
|---|---|---|---|---|
| All | 0.483 [0.393, 0.589] | +0.020 | 0.505 [0.399, 0.642] | 0.548 [0.416, 0.668] |
| Band | 0.225 [−0.019, 0.454] | +0.003 | 0.258 [0.002, 0.534] | 0.758 [0.513, 0.999] |

By time left (w fitted on all samples): about 0.67 at 60 s or less, about 0.27 above
60 s. In the band the split vanishes: 0.25 and 0.22.

## Out of sample (leave one day out)

Mean log loss minus the market's. Negative is better. Intervals cluster by window.

| Method | All samples | Band |
|---|---|---|
| 50/50 (old live value) | −0.0025 [−0.0031, −0.0019] | +0.0010 [−0.0003, +0.0023] |
| w fitted on all | −0.0025 [−0.0031, −0.0019] | +0.0009 [−0.0003, +0.0022] |
| w fitted on the band | −0.0020 [−0.0022, −0.0017] | +0.0002 [−0.0004, +0.0008] |
| w by time left (≤ 60 s / > 60 s) | −0.0027 [−0.0032, −0.0023] | +0.0006 [−0.0004, +0.0016] |
| free a, b1, b2 | −0.0026 [−0.0033, −0.0020] | −0.0012 [−0.0024, −0.0001] |
| market recalibrated alone (a, b on logit p_mkt) | not run | −0.0024 [−0.0035, −0.0012] |

The free blend's small gain in the band comes from recalibrating the market price
(a = 0.024, b = 1.08: the fill price is slightly underconfident), not from the model.
The market recalibrated alone does better than the free blend. The decision rule in
`model.blend_fit.report` needs both a b1 lower bound above 0 in the band and a band
blend that beats the market out of sample. The second fails, so the weight is 0.

The result holds when p_mkt is the last fill, the median of 20 fills in 5 s or the median
of 5 fills in 2 s. The weight fitted on all samples ranges 0.43 to 0.50. In the band it
ranges 0.13 to 0.33, and no band blend beats the market.

## Calibration

The largest gap over deciles with 200 or more samples, in percentage points (plan target:
2 pp or less per bucket):

| Time left | Market | Model | 50/50 |
|---|---|---|---|
| ≤ 60 s | 3.8 | 6.7 | 4.7 |
| 60 to 150 s | 4.4 | 5.1 | 6.0 |
| > 150 s | 2.0 | 1.8 | 1.1 |

The model's scale is close: the probit fit of `Phi(c z)` gives c = 1.05, so the EWMA sigma
is at most about 5% too high. The isotonic F_cal of 7.3 is not built; the gaps near
the close say it would help there.

## Limits

- p_mkt comes from fills, not the book mid the live app blends with. Fill-price noise and
  staleness flatter the model, so the true live weight is, if anything, lower.
- Log loss at fixed times does not measure what a maker cares about most: reacting to an
  index move before the book does. That is the plan's primary metric (simulated markout
  of quotes centred on p_fair versus mid). It needs the Phase 3 simulator, so the Phase 2
  gate is not passed.
- 15 days, one fee regime (the API taker rebate). Refit weekly as the plan says, and
  whenever the quoting band changes: the weight depends on the band.
- The other section 9 parameters (c0, c1, theta, gamma, sizes, breaker levels) depend on
  our own fills and queue position (E3, Phase 3). They are still starting guesses.
