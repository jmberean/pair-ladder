# Polymarket leads our feeds; no venue-only reversion (Dec 7, 2026)

Two tape studies from the external review's round 3
(`docs/results/gemini_review_assessment_20261207.md`), on the 71 clean BTC 5m windows with
recorded books (Dec 6 to 7; the Dec 6 halt and recorder gaps excluded, `analytics/tape.py`).
Every series is on local receive time. Code: `analytics/leadlag.py`, `analytics/fair_filter.py`;
numbers: `reports/leadlag_20261207.json`, `reports/fair_filter_20261207.json` (snapshots: the
tape is still growing).

## A. Lead-lag around venue jumps

683 jumps of the venue mid of 2c or more within 300 ms, pre-jump mid in the quoting band, 10 s
refractory. Mean jump 2.35c. Feed moves converted to cents with the model's delta, measured from
t0 - 500 ms, sign-adjusted (cents):

| Lag | 0 | +0.5 s | +1 s | +2 s | +3 s | +5 s |
|---|---|---|---|---|---|---|
| Venue mid | 2.35 | 2.29 | 2.36 | 2.35 | 2.40 | 2.07 |
| Nowcast (20 ms) | 0.61 | 1.59 | 2.02 | 2.30 | 2.47 | 2.18 |
| Coinbase spot | 0.52 | 1.93 | 2.23 | 2.35 | 2.43 | 2.13 |
| BIP future | 0.62 | 2.08 | 2.27 | 2.28 | 2.32 | 2.01 |

"Spot-flat" jumps (all three feeds under 0.5c at t0, n = 93): feeds reach 1.1 to 1.7c of a
2.2c jump within 1 s; venue and feeds then drift back together (venue 1.3c, feeds 0.3 to 0.7c
at +5 s). Hedged 30 s venue follow-through on these: +0.83c [-1.12, +2.84], no reversion.

**Reading.** Polymarket's book moves 0.5 to 1.5 s before every feed we record (7-exchange
nowcast, Coinbase spot, Coinbase's BTC future). Its jumps are real moves, fully confirmed by
spot within 1 to 2 s. Moves that look unbacked by spot are moves we see late. The overshoot
hypothesis is dropped. Side result: the model's delta scales spot moves to the venue's size
almost exactly.

## B. Lagged-mid fair value (complementary filter)

Fair follows the nowcast at once (beta × delta × dS) and the venue mid with time constant tau,
clamped within 3c of mid; tau = 0 is today's spot propagation. Target: the spot-hedged mid 15
and 30 s ahead, ~5,670 in-band one-second samples, window-clustered bootstrap.

- tau = 2 to 4 s beats tau = 0 at both horizons: MSE 101.9 vs 104.0 cents² at 30 s (beta 0.85),
  about 2%. On dislocation samples the paired gain is -5.75 cents² [-9.4, -2.5]. The adoption
  rule as written passes (gamma 1.07).
- But the gain depends on the 3c clamp (without it, dislocation p = 0.05 at 30 s, 0.20 at
  15 s), and a venue-only control (beta = 0, a plain EWMA of the mid) is worse than tau = 0 at
  every tau. So the gain comes from keeping spot moves in the fair value across venue frames,
  not from venue-only reversion. Consistent with A.

**Reading.** A small refinement is available (hold spot-implied shifts for a few seconds
instead of dropping them at the next venue frame), worth perhaps 1% to 2% of fair-value error.
Not a priority, and it does not rescue the overshoot idea.

## What this means for the strategy

Our deep resting quotes (2 to 3 ticks back) fill only when the venue travels to them, and A
says such travel is information that our feeds see 0.5 to 1.5 s later. Cancel-on-spot cannot
protect a quote against a move the venue makes first. This fits the live fills (5 s markout
-1.8c on 11 maker fills, run 4's 16:20 window). It is the strongest evidence so far against
quoting this market from our feeds at our latency. Next: put it to the external reviewer, and
decide on the live run as a measurement (do live fills coincide with venue jumps?).
