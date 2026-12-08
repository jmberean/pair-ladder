# Round 8 replays: K3 at 2.5 bp and the weighted nowcast composite (Dec 8, 2026)

Scripts (all read-only on project data, nothing keyed, no live or paper run):
- `scripts/round8_replays/r8_common.py`: loaders, the nowcaster replay, window-clustered intervals.
- `scripts/round8_replays/q1_k3_2p5.py`: Q1, K3 at 2.0 versus 2.5 bp.
- `scripts/round8_replays/q2_composite.py`: Q2, weights, walk-forward tests, drop and freeze.
- `scripts/round8_replays/q2_extra_seconds.py`: Q2, the seconds the composite would reopen, shadow and book moves.

Intervals are window-clustered (5-minute windows, cluster-t with G - 1 df, `census.stats.cluster_t_ratio`).
Labels: CONFIRMED (the number is reproduced and the test has the power to show it), PLAUSIBLE (the
direction holds but the sample or the replay limits the claim), HYPOTHESIS (not distinguishable from zero here).

## Verdicts

1. **K3 at 2.5 bp: reject for now (PLAUSIBLE).** The gain is 0.38% of live time that other gates would
   allow to quote (interval 0.01 to 0.75%), not the 2.1% the audit quotes. The one break-like episode in
   the live record would have passed at 2.5 bp. Nothing shows the 2.0 to 2.5 bp seconds are adverse, but
   nothing shows they are worth opening either.
2. **Weighted composite: need more data, no live change (CONFIRMED on the real index at 60 s; PLAUSIBLE on the failure risk).**
   Against the official 60-print settlement series the composite tracks 60 s index moves better than the
   median in every walk-forward split, and the s_e gate opens far more often on the proxy. The single
   failure that matters is a heavy venue (Crypto.com) whose mid freezes while the book still updates:
   exceedances roughly double. The extra seconds show no clear markout cost (intervals span zero).
   Shadow-log the composite before any change to the weights or to the quoting.
3. **Combined: not applicable.** The two verdicts do not point the same way. The estimates are given below for the record.

## Q1. K3 at 2.5 bp instead of 2.0 bp

**Method.** The live nowcaster logs one residual per decision row (`nowcast_resid_bp`, last print only).
Consecutive distinct values are successive prints, so the live residual series was rebuilt from the decision
rows (`scripts/round8_replays/q1_k3_2p5.py`). K3 is a function of the last three residuals
(`strategy/live/app.py`, `_kill_switches`), so the 2.5 bp what-if is exact on this series. The rebuilt series
reproduces 120 of the 122 logged K3 trips within 1.5 s (CONFIRMED). The replay of the recorded books was
not used for the what-if: it matches live residuals with correlation 0.87 and mean absolute difference
0.19 bp, and it understates the tail at trip times.

**Numbers** (12,741 s of live time, 15 runs, Dec 7 15:10 to Dec 8 15:00):

| | value |
|---|---|
| halted time at 2.0 / 2.5 / 3.0 bp | 397.6 s (3.12%) / 132.9 s (1.04%) / 46.6 s (0.37%) |
| halted at 2.0 but not 2.5 | 264.7 s = 2.08% of live time (66.6% of the 2.0 halt time) |
| of those, time where the nearest non-halted decision was quoting | 47.5 s = 17.9% of it = **0.38% of live time [0.01, 0.75], 53 windows** |
| K3 episodes at 2.0 bp | 120; peak residual p50 2.32, p90 3.29 bp |
| episodes that 2.5 would not have halted (peak ≤ 2.5) | 81 of 120 (67.5%), 257 s of halt time |

The 2.0-only seconds are mostly out of band: the nearest non-halted state was "outside moneyness band"
for 92 of 184 shadow fills there, "quoting" for 38. That is why the quotable share is small (PLAUSIBLE: the
nearest-decision rule is an approximation of the other gates).

**Markouts** (shadow touch|k0|size 1, cents per contract, + favourable, state at fill time):

| state at fill | fills | windows | 1 s | 5 s |
|---|---|---|---|---|
| K3 2.0-only | 184 | 31 | −0.25 [−0.79, +0.29] | +0.35 [−0.56, +1.26] |
| quoting tag (normal quoting) | 1,467 | 40 | −0.37 [−0.49, −0.25] | −0.71 [−1.07, −0.35] |
| not K3-halted (all other states) | 8,533 | 53 | −0.44 [−0.52, −0.36] | −0.49 [−0.65, −0.32] |
| K3 halt at 2.5 too | 81 | 21 | −0.12 [−0.89, +0.66] | −0.57 [−2.34, +1.20] |

No excess adverse selection in the 2.0-only seconds (PLAUSIBLE: 184 fills is small, and the intervals are wide).
Recorded Up-book moves of at least 1c in 5 s (202 seconds in 26 windows in the 2.0-only set; 1,607 in the
quoting set): down 50.5% [40.8, 60.2] against 45.6% [41.0, 50.1]; up 30.7% [17.9, 43.5] against 43.4%
[38.7, 48.2]. No clear difference in direction, and the intervals overlap. Real fills inside 2.0-only
seconds: 2 (both 1-lot bids). Too few to read.

**Real proxy breaks.** The recorded venue state in live time is almost always clean: 119 of the 120 K3
episodes had all seven venues present and proxy venue ages at or under 1 s. Of those, 80 peaked between 2.0
and 2.5 bp and 39 above 2.5 bp, so the seconds 2.5 would release are fresh-venue residual spikes, not
feed breaks. One episode is break-like: run 20261208T052827Z-81211 at 1796708411 (05:40:11 UTC Dec 8), six venues,
a venue 2.7 s stale, peak 2.49 bp over 2.9 s. A 2.5 bp limit would have missed it (HYPOTHESIS: n = 1). This
is the only evidence against 2.5 bp that the live record supplies, and it points that way.

**Agreement with the audit.** W2-5's direction (2.0 bp halts with no 5 s harm at 2 to 3 bp) is consistent
with our markouts. Its +2.1% uptime is the raw 2.0-only time; the quotable share is 0.38%. Its 1 s figure
(−0.33) and ours (−0.25 [−0.79, +0.29]) agree within the interval.

## Q2. Weighted nowcast composite

**Weights** (NNLS, normalised; Coinbase, Kraken, Bitstamp, Gemini, Crypto.com, Bullish, LMAX):

| fit | weights |
|---|---|
| P2, proxy target, Dec 6 evening + Dec 7 | 0.38, 0.08, 0.00, 0.05, 0.43, 0.06, 0.00 |
| P1, proxy, Dec 6 evening | 0.29, 0.07, 0.00, 0.05, 0.43, 0.17, 0.00 |
| P4, proxy, Dec 8 | 0.30, 0.03, 0.00, 0.06, 0.50, 0.12, 0.00 |
| R2, real 60 s target, Dec 6 evening + Dec 7 | 0.25, 0.09, 0.05, 0.02, 0.46, 0.14, 0.00 |
| R1, real, Dec 6 evening | 0.15, 0.08, 0.04, 0.06, 0.48, 0.19, 0.00 |
| R4, real, Dec 8 | 0.12, 0.06, 0.07, 0.02, 0.57, 0.16, 0.00 |

Within each target the weights are fairly stable across days (Crypto.com 0.43 to 0.50 on the proxy). Across
targets they are not: Coinbase is 0.29 to 0.39 on the proxy and 0.12 to 0.26 on the real index; Bullish is
0.05 to 0.17 on the proxy and 0.13 to 0.19 on the real index (CONFIRMED). The 10-minute block intervals are
approximate (resampled blocks with duplicates collapsed).

**Validation of the yardstick.** The proxy's 60-print mean matches the official settlement series with a
median absolute difference of 0.13 bp, sd 0.40 bp, mean +0.14 bp (77,233 seconds, CONFIRMED). The official
series is a 60-print average, not an instant print, so it cannot drive the 1 s nowcast. It is used for the
60 s change, where I(t) − I(t−60) = 60 (Off(t) − Off(t−1)) is an exact real-index change. The CF reference prints in `data/index/btc-usd/brti_reference/` cover only Nov 30, so they cannot test Dec 6 to 8.

**Live-equivalent gate on the proxy prints** (walk-forward, fit before test):

| test day, weights | spot | s_e p50 | s_e < 0.5 | \|e\| > 2.0 bp in last three prints |
|---|---|---|---|---|
| Dec 7, P1 (n 57,691) | median | 0.697 | 11.1% [8.1, 14.1] | 5.75% [4.89, 6.61] |
| Dec 7, P1 | composite | 0.495 | 51.5% [46.4, 56.5] | 1.90% [1.44, 2.35] |
| Dec 8, P2 (n 14,496) | median | 0.659 | 16.2% [8.8, 23.6] | 5.17% [3.55, 6.78] |
| Dec 8, P2 | composite | 0.485 | 54.3% [43.9, 64.7] | 2.73% [1.53, 3.93] |

Replay check: median s_e p50 0.671 and share below 0.5 at 18.0% in live time, against 0.627 and 21.7% in the logged
decision rows. This agrees with the audit's W3-6 numbers (CONFIRMED on the proxy).

**Tracking the real index at 60 s** (walk-forward; error bp of price, paired against the median on the same seconds):

| test | spot | 60 s RMSE | \|e\| > 2 bp | e² minus median [interval] |
|---|---|---|---|---|
| Dec 7 (P1) | median | 1.44 | 8.8% | - |
| Dec 7 (P1) | composite P | 1.26 | 3.6% | −0.48 [−0.64, −0.32] |
| Dec 7 (R1) | composite R | 1.25 | 3.7% | −0.51 [−0.59, −0.44] |
| Dec 8 (P2) | median | 1.40 | 6.6% | - |
| Dec 8 (P2) | composite P | 1.31 | 3.5% | −0.24 [−0.37, −0.11] |
| Dec 8 (R2) | composite R | 1.30 | 2.8% | −0.28 [−0.49, −0.07] |

Reverse splits (fit Dec 8 tested on Dec 7; fit Dec 7 tested on Dec 8) give the same sign with intervals
excluding zero (Dec 7 R4 −0.53 [−0.60, −0.46]; Dec 8 R5 −0.28 [−0.49, −0.06]). **CONFIRMED on the real index,
two days, walk-forward.** The gain is smaller in bp² than on the proxy.

**Drop one venue** (Dec 8, P2 or R2 weights, median recomputed without the venue):

| dropped (P2 / R2 weight) | composite s_e < 0.5 | median s_e < 0.5 | 60 s e² minus median |
|---|---|---|---|
| none | 54.3% | 16.2% | −0.28 [−0.48, −0.07] |
| Coinbase (0.38 / 0.25) | 47.7% | 11.5% | −0.39 [−0.59, −0.19] |
| Kraken (0.08 / 0.09) | 55.4% | 22.6% | −0.26 [−0.47, −0.05] |
| Crypto.com (0.43 / 0.46) | 34.7% | 13.6% | **+0.05 [−0.31, +0.42]** |
| Bullish (0.06 / 0.14) | 53.1% | 19.7% | −0.30 [−0.39, −0.21] |
| Gemini, Bitstamp, LMAX | 53 to 54% | 14 to 27% | −0.28, −0.25, −0.10 |

A dropped venue is renormalised out, so a stale venue (no update for 2 s, which the live app already drops)
is not catastrophic: the composite still beats the median on the gate for every single drop. Losing
Crypto.com does remove the 60 s edge (CONFIRMED).

**Frozen venue** (a venue's mid held at its value for 60 s while its book keeps updating, which the 2 s age rule does not catch;
100 random episodes on Dec 8, 4,849 seconds; proxy prints; low power):

| frozen venue (P2 weight) | composite \|e\| > 2 bp | median \|e\| > 2 bp |
|---|---|---|
| Crypto.com (0.43) | **11.8% [7.9, 15.8]** | 5.2% [3.1, 7.3] |
| Coinbase (0.38) | 6.7% [4.2, 9.2] | 5.9% [3.7, 8.1] |
| Kraken, Bitstamp, Gemini, Bullish, LMAX | 1.1 to 1.7% | 2.5 to 4.7% |

This is the failure mode the audit flagged. A frozen Crypto.com roughly doubles the composite's exceedances
and its intervals do not overlap the median's (PLAUSIBLE: one day, 100 episodes). A guard is needed before any
live use: a freeze detector (a venue unchanged for N seconds while the others move) or a cap on any one venue's weight.

**Extra seconds** (`q2_extra_seconds.py`, live time, 9,478 seconds): the composite's nowcast_ok is true and the
median's false in 3,248 seconds (34%). Shadow fills in those seconds (blocked tag quoting or nowcast off):

| shadow quote | extra (E) | base (B) | extra minus base [interval] |
|---|---|---|---|
| touch|k0, 1 s | −0.26 (386 fills, 21 windows) | −0.24 (771, 21) | −0.02 [−0.36, +0.33] |
| touch|k0, 5 s | −0.77 [−1.43, −0.11] | −0.16 [−0.64, +0.32] | −0.61 [−1.41, +0.21] |
| fair|k1 (1 tick), 1 s | −0.53 (135, 19) | −0.29 (267, 20) | −0.25 [−1.03, +0.65] |
| fair|k1, 5 s | −0.97 | −0.85 | −0.12 [−1.77, +1.61] |
| fair|k2 (2 ticks), 1 s | −0.63 (63, 19) | −0.43 (125, 19) | −0.21 [−1.38, +0.74] |

Recorded Up-book moves of at least 1c in 5 s: down 40.2% [34.4, 46.0], up 44.9% [39.7, 50.1] in E against
down 44.4% [40.5, 48.2], up 40.9% [36.5, 45.3] in B. No net directional difference (HYPOTHESIS for any
directional cost). The extra-seconds cost is a point estimate of about 0.2 to 0.6c per contract, with intervals
spanning zero.

**Uptime.** The composite barely moves uptime. The s_e gate widens quotes rather than stopping them,
except near 50c in the last 120 s. In that block the composite lifts 20 s of 9,478 live seconds (0.21% of live time,
an upper bound because the delta rule is not logged; too few seconds for an interval). Its main effect is
on the width of quotes (about 1c closer in the widened seconds, the audit's W2-4), not on uptime.

## Q3. Combined estimate

The verdicts do not point the same way, so no combined recommendation is made. For the record, if both were
adopted: uptime at most about 0.6% of live time (0.38% [0.01, 0.75] from K3 plus 0.21% upper bound from the
composite's nowcast block). Markout cost: no measurable cost from K3 (2.0-only markouts are not worse than
normal quoting), and about 0.0 to 0.6c per contract at 1 to 5 s in the seconds the composite would reopen, with
intervals spanning zero.

## Disagreements with the audit scripts

- `w2_c_nowcast_gates.py` and `w2_c_candidates.py`: agree with the replay's halted time (logged 395 s
  against the rebuilt 398 s). Disagree on the value of the 2.5 bp change: 2.08% raw, 0.38% quotable.
- `w3_c_nowcast_composite.py`: reproduces on the proxy (its test-day s_e p50 0.48 to 0.49). Its caveat that
  the weights are "validated on the proxy only" is answered in part: the composite also tracks the real index
  at 60 s (CONFIRMED), and the real-index weights differ from the proxy weights.
- The audit's "Crypto.com is a single point of failure" holds for a frozen venue (11.8% against 5.2%), not for a
  dropped venue (renormalised; the gate still beats the median).

## What could not be done

- **Real 1 s prints.** No CF prints overlap the books (`brti_reference` is Nov 30 only). The nowcast was not tested against real instant prints; the real-index test is at 60 s against the official 60-print series.
- **`validate-brti` was not run,** and the CF page was not fetched.
- **Official series:** 42 hourly calls to the public settlement endpoint, 1.1 s apart, cached under the session scratchpad (`round8_cache/asset_prices/btc/`), not in the project. The project's existing hours were read from `data/us/asset_prices/btc/`.
- **Rebuilt K3 series** misses about 3 to 6% of prints (log gaps over 1.5 s). The 120 of 122 trip match is the check.
- **Coverage.** The recorded data have gaps (Dec 7 05:00 to 14:00, Dec 8 01:30 to 04:30). The composite replay uses 57,691 seconds (Dec 7) and 14,496 (Dec 8) with proxy prints. Shadow and book evidence exists only in live time.
- **Delta rule** not logged, so uptime figures from the nowcast block are upper bounds.
- **Freeze test** is low power (100 episodes, 4,849 seconds). The weight intervals are approximate.
- **Real fills** inside the 2.0-only seconds: 2. No inference from them.
- **Live behaviour.** The composite was not run in the live app or in shadow; the extra-seconds markouts are shadow ladder fills, not quotes.
- **Notes.** `notes.md` was not updated (outside this task's file rule). The lead should record the 0.38% quotable figure and the real-index result there.
