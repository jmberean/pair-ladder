# Conclusion with the evidence we have (Dec 8, 2026)

The user asked to stop all background work and conclude. All recorders, paper runs and
scheduled jobs were stopped at ~01:40 UTC Dec 8. Nothing is trading. This is where the
evidence stands.

## The answer

**At our access tier (Retail REST, ~65 ms), resting maker quotes on Polymarket US crypto
Up/Down markets do not show an edge we can capture.** The one remaining open lead (1h markets
on XRP and ETH) was not tested to a decision: its gates needed ~3 more days of recorded books.

## Evidence, strongest first

1. **Someone sees BTC moves before us.** On 683 BTC 5m venue jumps the Polymarket book moved
   0.1 to 1.5 s before every feed we record; 100 ms before a jump the best feed showed 22% of
   it (`docs/results/leadlag_fair_filter_20261207.md`). Live, 99.5% of our price improvements
   were beaten within ~240 ms (run `20261207T172759Z-18009`). How many firms, and how fast in
   absolute terms, we cannot measure.
2. **Live results are small and noisy.** 8 live runs, 92 fills, venue cash -$0.27 overall
   ($35.0136 to $34.7444). Dec 7 maker fills: 30 s markout -3.3c mean, but one whipsaw window
   carries more than all of the loss; without it +1.3c over 45 fills. Fills within 0.5 s of
   placing lose ~10.8c (`reports/live_fills_20261207.csv`). Last run (Dec 8 00:26): +$0.23,
   19 fills, 30 s +2.2c (4 windows).
3. **Touch makers as a group earn ~1 to 1.5c per contract on BTC 5m**; the edge goes to whoever
   is first in the queue, which we are not.
4. **Ideas tested and not supported** (rounds 7 and 8 in
   `docs/results/gemini_review_assessment_20261207.md`): overshoot catching, joining after a
   reprice, quoting early in the window, rollover mispricing, BTC leading alts, 5m/15m
   inversions (real relation, arbitraged within fees), a "when (not) to quote" classifier
   (no out-of-sample signal, `docs/results/quote_filter_test_20261208.md`, with the caveat that
   it tested join-the-touch quotes, not our live placement rule), time-of-day scheduling
   (`reports/time_of_day_edge.json`: only BTC 5m 04:00 to 08:00 UTC, on tick-rule sides).
5. **Direct access is not open to us.** The institutional tier needs an entity with ECP status
   and a participant agreement; FIX needs a 0.075% volume share.

## Leads left open (none decided)

| Lead | Evidence so far | What a decision needs |
|---|---|---|
| XRP / ETH 1h making | Tick-rule census Nov 22 to Dec 6: all makers XRP 1h +4.1c [+1.0, +7.3], ETH 1h +1.8c [+0.1, +3.4] at settlement (`docs/results/census_1h_20261207.md`). 1.4 h of paper (stopped early): XRP 1h 12 fills, ETH 1h 19 fills, one window each, no inference possible | ~3 days of 1h books plus Time & Sales, then the quote-rule census and the calibrated replay (`docs/plan_1h_test.md`) |
| XRP 5m step inside a stale 3c+ spread | Complete fills Dec 6 to 7: 30 s +2.3 to +3.0c, lower bounds above 0, ~0.5 to 0.7 fills a window | 3+ days |
| BTC 5m 04:00 to 08:00 UTC | +0.74c [+0.37, +1.11], both weeks, tick-rule sides only | quote-rule sides over weeks |
| Fast-maker economics | ~1c per contract on ~54M contracts a day | an entity with direct access; a different project |

Even if a lead passes, the size at the $10 cap is cents to ~$20 a day.

## State of the code and data

- Code fixes this session (unit-tested; 828 unit tests and 71 fault drills pass): K11 two-fill
  netting, ledger netting by position (+$2.00 correction booked), REST positions-lag grace for
  K9 (`POS_LAG_GRACE_S`; **not yet run on paper**: the smoke was stopped with everything else),
  1h support (`--horizon 1h`), recorder SIGTERM flush, census divide-by-zero.
- Research tools added: fill-model calibration, alt quote replay, round-7 and 8 checks,
  time-of-day census, quote-filter test (all under `scripts/`).
- Ledger: run `20261208T002653Z-51490` has +$0.05 from two K9 ghost fills (venue +$0.23, ledger
  +$0.28); a correction row awaits the user's OK.
- Recorders are stopped: books, prints, index and signals have a gap from ~01:40 UTC Dec 8.
  Restarting them is needed before any of the open leads can be tested.
- Nothing committed since `ddf4cd5`; branch `alt-coin-test`.

## Addendum: the 1h lead checked with the data we have (Dec 8, ~02:30 UTC)

Two checks, no new recording (`reports/census_<coin>-1h_nov08_nov21.json`,
`scripts/stress_1h_census.py`, `reports/stress_1h_census.json`):

- **Out of sample (Nov 8 to 21, never used before):** target-bucket maker edge XRP 1h +5.8c
  [-1.2, +13.5], ETH 1h -0.2c [-3.8, +3.3], SOL 1h +4.5c [-0.2, +9.3], BTC 1h -0.4c. ETH does not
  replicate; SOL, flat before, turns positive. The coin that "wins" changes by period.
- **Stress test of Nov 22 to Dec 6:** XRP 1h is fragile: the top 1% of fills carry 62% of target
  P&L (without them +1.7c [-0.8, +4.2]), one window (Dec 4 08:00 UTC, a burst of 175-lot fills at
  0.50) is 28% of it. ETH 1h holds better within its period (trimmed +1.6c [+0.5, +2.6], 11 of 15
  days positive) but is erased if half of its zero-tick sides are adverse, and it fails out of
  sample. SOL and BTC (controls) flat.

**Verdict:** the specific "XRP and ETH 1h" lead does not hold up. What survives is a weak, broad
pattern: makers on the thin alt 1h books earn roughly +2c a contract at settlement in most
periods, resting on tick-rule sides, on $250 to $1,000 of taker flow an hour per coin. It is not
enough to justify a live test at the $10 cap, and confirming it needs days of quote-rule books.
The 1h plan (`docs/plan_1h_test.md`) is closed at this point.
