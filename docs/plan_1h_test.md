# Plan: test making on the 1-hour Up/Down markets (XRP and ETH), Dec 8 to ~Dec 19, 2026

**Why.** A tick-rule census (Nov 22 to Dec 6, ~358 windows per coin,
`docs/results/census_1h_20261207.md`) shows all makers on XRP 1h earning +4.1c [+1.0, +7.3] per
contract where we would quote, and ETH 1h +1.8c [+0.1, +3.4], steady across weeks, with flat
30 s markouts: the edge comes at settlement, not from beating fast traders. A 1h contract is
about 10 to 20x less sensitive to a 1 bp move than a 5m contract mid-window, so our ~65 ms
latency matters far less. **Expected size if it works:** $5 to $20 a day at the $10 cap; at most
tens to low hundreds of dollars a day if scaled (all makers together earn ~$350/day on XRP 1h,
~$500/day on ETH 1h). The point of this test is to show we have any edge at all.

**Rules that still hold.** Every order goes through the $10 guard; same app code in paper and
live; the user starts and stops every live run; stop at the first gate that fails.

## Gate A: does the edge survive real sides? (data only, Dec 8 to 10)

1h books and stream prints are recorded since Dec 7 23:35 UTC (`us-record`, `[record]
horizons`). After 3 days (~72 windows per coin) and each day's Time & Sales file (~23:30 UTC):

- `pl us-tns --day D` (1h products are in the default list now) and `pl us-settle` for the day.
- `pl us-census --product xrp-1h --sides exact` and `eth-1h` on the recorded-book days: quote
  rule and stream sides only, tick-rule fills dropped.
- Side-inference check on 1h: quote rule vs stream-printed sides (`pl us-match`), and the
  tick-rule bias on the same fills, as done for BTC 5m.

**Pass:** target-bucket maker edge positive with lower bound above 0 on XRP 1h or ETH 1h, and
no sign that the tick rule inflated it (paired bias at or below 0, as it was on BTC). Too few
windows after 3 days: extend to 5. **Fail:** both point estimates at or below +0.5c, or bias
explains the edge. Then stop and write it up.

## Gate B: would *our* quotes have earned it? (replay, Dec 9 to 11)

All makers earning is not the same as a slow 1-contract maker at the back of the queue earning.

1. Extend `scripts/r7_maker_postures.py` into a replay of the actual alt quoting rule (join the
   touch, h = 1 tick, skew `r = p - gamma q p(1 - p)`, q_max, same-side pause, jump pause, out
   of the last N s) on recorded 1h books, with fills from Time & Sales: queue ahead = displayed
   size at our price when we join, filled only by prints at our price beyond that queue or
   through it; others' cancels never move us forward; 35 ms to live, 65 ms to cancel.
2. **Calibrate first** (round 8 advice): replay the Dec 7 BTC 5m live runs through the same
   simulator. Require simulated fills within 0.8 to 1.2x of the 70 live maker fills and
   simulated 30 s markout within 1.5c of live. If it fails calibration, fix the simulator
   before trusting any 1h result.
3. Run it on XRP 1h and ETH 1h, all recorded days.

**Pass:** P&L at settlement per contract positive with a window-clustered lower bound above 0,
at least 2 fills per window, and no single window carrying more than a third of the total (the
Dec 7 lesson). **Fail:** stop.

## Build (in parallel, Dec 8 to 9; order-path code, built and reviewed by the lead)

- `venues/pm_us/markets.py`: `HORIZON_S` lacks "1h" (`window_at` would raise); derive it from
  the horizon string like `LiveParams.horizon_s`.
- `pl us-live` / `us-paper`: `--horizon 5m|15m|1h` alongside `--asset`; a `[live_alt_1h]`
  config block. Starting values: join the touch (c0 0.5c, c1 0), q_max 5, out of the last 120 s,
  vol half-life ~1800 s (300 s is tuned to 5m), fill pause 15 s, jump pause 10c/60c as for alts,
  exits off below 5 contracts (positions held to settlement, where the edge is).
- KPI time-to-close buckets scaled to the horizon (`strategy/live/kpi.py` assumes 5m).
- One account, one app: two live processes would read each other's fills as unexplained cash
  (K11). Run one coin at a time, or extend the app to quote two products in one process (only
  if Gate B says both are worth it).
- Unit tests for the 1h window lookup and params; full unit suite and fault drills; then a
  1-hour paper smoke per coin.
- Small ops item: a SIGTERM flush in `us-record` before its next restart.

## Gate C: paper (Dec 10 to 12)

`pl us-paper --asset xrp --horizon 1h --duration 86400` (then ETH). Paper is an upper bound on
fills (it filled 3 to 10x more than live on BTC). **Pass:** no mechanical faults (kill-switch
trips other than known noise, ledger/cash mismatches, crashes), quoting uptime sensible, and
settlement P&L not clearly negative. Compare paper fills with the Gate B replay over the same
windows.

## Gate D: live under the $10 cap (Dec 12 to ~19, user starts each run)

XRP 1h first (stronger census), ETH 1h after or alternating by day. 1 contract per order,
q_max 5, existing daily loss limit. Statistical power: settlement P&L has an sd of ~50c per
contract, so telling a 3c edge from zero takes ~1,000 contracts; at 10 to 20 contracts per
window that is 50 to 100 windows, i.e. 3 to 5 days of near-continuous running.

**Stop early** if, after 24 windows, settlement P&L per contract is below -2c with an upper
bound below 0, or any accounting halt (K9, K10, K11) is not explained within the hour.
**Continue** while the interval straddles 0. **Go** (consider a larger cap, a user decision):
lower bound above 0 after at least 50 windows, with no window carrying more than a third of P&L.

## Side test: a "when not to quote" classifier (offline, Dec 8)

Not a price predictor: it predicts whether placing a quote right now will be filled into a
move, so the app skips bad moments. Motivation: in the Dec 7 live run, fills within 0.5 s of
placing lost -10.8c on average vs -0.7c for the rest. Built offline on recorded BTC 5m books
and the complete tape with the calibrated fill model (`scripts/quote_filter_test.py`,
`docs/results/quote_filter_test_20261208.md`): candidate join-the-touch quotes every second,
features known at placement time only, walk-forward validation by window blocks.

**Use:** if it reduces losses on a held-out period, add it to the 1h replay (Gate B) and the
paper runs as an extra no-quote rule; it does not change live settings until it passes there.
It is not expected to make BTC 5m profitable on its own.

## What gets recorded and where

Each run's report row in `notes.md` ("Current performance and KPIs"); gate results in
`docs/results/` (one file per gate); the plan's status table (E2 row and row 5) updated in the
same change; the decision at each gate written in `notes.md`.
