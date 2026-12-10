# Notes: what we've learned

A running record of things learned along the way: venue behaviour seen on the wire,
gotchas, operating lessons and decisions. Newest first within each section, each with a
date and a pointer to the evidence. When an entry turns out wrong, strike it through and
say what replaced it. Longer write-ups live in `docs/results/`; the plan's status table
tracks state, this file tracks knowledge.

## Status (2026-12-10, ~7:00 AM ET)

Overnight (Dec 9 10:56 PM to Dec 10 7:16 AM ET), 4 clean live runs: +$1.06, +$0.01, -$1.18 and about -$0.05, so roughly -$0.16 in all. The live band A/B reached 60 windows per arm: band 0.28-0.44 (arm B) beat the base band in all 5 runs by +4.9c a window (run-block CI +2.2 to +7.4), with B's own mean +2.9c (CI +0.05 to +5.0) and 90% of windows won (`docs/results/band_ab_live_20261210.md`). Decision for you: switch both arms to band B; I kept the A/B running instead of switching on my own, because B's lower bound is only at zero. Codex's review of the Gemini fix found 5 real send-path bugs, now fixed (`aa1765b`); since 6:00 AM ET the venue has listed no crypto 5m windows (unscheduled), so the last run idled.

## Earlier status (2026-12-09, ~5:00 PM ET)

Live pilots on BTC 5m under the $10 guard, 2-hour runs back to back; the current run is `20261210T015556Z-60511`
(started 8:55 PM ET, band 0.28-0.44 A/B on odd windows, Codex audit fixes in). Posture: band exception, T-90 flatten, lock 1c, close ramp 8c, fast-tick nowcast; A/B
model_weight 0.25 on odd windows (read at 60 traded windows per arm). With the lock + ramp: 33 of 45 traded
windows won (73%, was 54%), -$0.49; avg win ~+6c vs avg loss ~-21c, so the open problem is the mean. Recorders up.
Dec 9 Time & Sales check (fast-feed replay, lock confirm on Dec 9) runs by itself after ~6:30 PM ET.

## Conclusion (2026-12-08, ~01:45 UTC)

The user asked to stop everything and conclude: `docs/results/conclusion_20261208.md`. All
recorders (`us-record`, `stream-brti`, `record-signals`), both 1h paper runs (stopped after 1.4 h:
XRP 1h 12 fills, ETH 1h 19 fills, one window each) and the in-session jobs are stopped; data has a
gap from ~01:40 UTC Dec 8. The handoff below describes the state just before; its "Running"
list no longer holds. The K9 lag fix has not had its paper smoke.

## Handoff (2026-12-08, ~01:30 UTC, fourth session)

**Where we are.** BTC 5m making at our speed stays structurally disadvantaged (tape: the venue
leads every feed; ~99.5% of our price improvements are beaten within ~240 ms), though the live
loss figure rests mostly on one whipsaw window (17:35 Dec 7). Direct access is for qualifying
entities only (ECP, participant agreement; FIX needs 0.075% volume share). The user chose to test
the 1h markets: `docs/plan_1h_test.md`. Tick-rule census: XRP 1h makers +4.1c, ETH 1h +1.8c at
settlement, SOL/BTC 1h flat. 1h build done (`--horizon 1h`), fill model calibrated on live orders
(half credit: 70 vs 68 fills), quote replay built (`scripts/replay_alt_quotes.py`).

**Running (detached):** `us-record` (now incl. 1h and 1d), `stream-brti`, `record-signals`; 24 h
paper on XRP 1h (`20261208T000714Z-49858`, port 8767) and ETH 1h (`20261208T000854Z-50153`, port
8768), both end ~00:08 UTC Dec 9. In-session only: a daily job (18:52 local) that pulls the day's
Time & Sales and reruns Gates A/B, and a watcher for the Dec 8 file.

**Next.** Gates A (quote-rule census, `--sides exact`) and B (replay, `--queue half` and
`strict`) on 1h once the Dec 8 file lands (~23:30 UTC Dec 8); decision ~Dec 10 with ~70 windows
per coin. Then Gate C review of the paper runs vs the replay, then Gate D live (user starts it).
Pending for the user: a -$0.05 ledger correction for the two K9 ghosts of run
`20261208T002653Z-51490` (venue +$0.23, ledger +$0.28); commit and push (nothing committed since
`ddf4cd5`). Leads parked: XRP 5m step-inside (positive on Dec 6 to 7 complete fills, needs 3+ days);
BTC 5m 04:00 to 08:00 UTC (tick-rule only); the quote filter retested on the live placement rule.

## Decision (2026-12-07, ~23:55 UTC)

The user chose to test making on the 1h Up/Down markets (XRP and ETH) instead of BTC 5m:
`docs/plan_1h_test.md` (gates A quote-rule census, B calibrated replay of our quotes, C paper,
D live under the $10 cap). BTC 5m live making is paused.

## Handoff (2026-12-07, ~22:20 UTC, third session)

**Where we are.** BTC 5m market making at our speed looks structurally adverse: Polymarket's
book leads every feed we have (fastest exchange book by ~100 to 200 ms), so our resting quotes
fill mainly when stale (live 30 s markout ~~-5 to -7c over 71 fills~~ -3.3c mean over 68 maker fills, bids -6.8c, asks +0.6c, Dec 7 export; -5 to -7c was the two busiest runs). The edge on every product
goes to the maker at the front of the touch. An alt-coin mode (`--asset eth|sol|xrp`) was built
and paper-tested for an hour per coin: inconclusive per contract with 7 to 8 windows (30 s:
XRP -6.1c, ETH -2.0c, SOL +1.3c, intervals ±6 to 12c), and mechanically we still fill behind one
fast maker, so no live alt test on that design. PR #3 merged to `main`; branch `alt-coin-test`
holds 6 commits since (not pushed): stream unsubscribe fix, z-space spot shift, gamma p(1 - p)
skew and exits (`inv_gamma = 0.02`), cluster-t run intervals, Student-t link (null), alt paper
results. 815 unit tests and 71 fault drills pass. Recorders running detached: `us-record`,
`stream-brti`, `record-signals` (now also ETH/SOL/XRP-USD). chrony fixed (polls 16 to 64 s).

**Open decision (the user's):** one more narrow paper attempt ("quote only when we'd be first":
step inside 3c+ spreads or only with ~0 queue ahead), or adopt Gemini's stop criteria and stop
market making on these products. Gemini round 7 (our problem and conclusion, asking for
solutions) is drafted for the user to paste; its answer lands in `gemini_resp.md`; vet every
claim against code and data before acting (rounds 1 to 6 verdicts in
`docs/results/gemini_review_assessment_20261207.md`; it made checkable errors in rounds 2, 5, 6).

**Next.** Push `alt-coin-test` and open a PR when the user asks. A live run to confirm the
netting fix on the wire (any live run under the $10 guard; netting caused both Dec 7 K11
trips). Resume the alt settle fetch only if the alt census still matters. Pending smaller items:
pause calibration by marginal markout (needs a strict trade-through replay), Crypto.com alt
books, the BTC-jump cross trigger for alts.

## Handoff (2026-12-07, ~17:30 UTC, second session)

**Done this session (merged to `main` as PR #3; now on `alt-coin-test`):** K7 times the venue wire only;
moneyness band float-edge fix and 2c keep hysteresis (`band_hysteresis = 0.02`); paper order
ids unique per session; `analytics/tape.py`, `analytics/leadlag.py`, `analytics/fair_filter.py`
with tests. Results: Polymarket's book leads all our feeds (fastest single book by ~100 to 200 ms,
the median nowcast by 0.5 s+), venue-only moves don't revert, so deep quotes on BTC 5m are
filled by information (`docs/results/leadlag_fair_filter_20261207.md`). ETH/SOL/XRP books are
thin and wide with flow: the leading candidate (round 4 in
`docs/results/gemini_review_assessment_20261207.md`). 789 unit tests and 71 fault drills pass.

**Update ~19:20 UTC:** pilot ran twice (rows below); both stops were K11 false trips from venue
netting, now fixed (`position_flow`). Gemini round 5 moved the alt plan: census on recorded-book
days only (~5 days, decide around Dec 11 to 12), record each alt's spot first. Next: restart
`record-signals` to pick up ETH/SOL/XRP; a short live run to confirm the netting fix; a census
mode that drops tick-rule sides; daily census reruns as Time & Sales files land (~23:30 UTC).

**Next, in order (as written at 17:30).**
1. Pilot run (operator launches in a terminal, nothing else using the API from this IP):
   `caffeinate -dims uv run pl us-live --live --duration 3600 --ui-port 8765 --flatten-on-stop`
   then `uv run python scripts/collect_run.py` and add the row below from `report.txt`.
   What to check against runs 3 and 4: cancels by reason (band cancels should fall from ~1/3);
   K7 trips (should be ~0, ack stats now venue-only, `wait_ms` logged on placed/canceled);
   quote life and req/s; fills, 5 s and 30 s markouts, cancel races; and whether each fill
   came within ~2 s of a 2c venue jump (`analytics/leadlag.find_jumps` on the run's window).
2. Resume the alt census (settle fetch was stopped at ETH Nov 24 to free the IP; idempotent):
   `uv run pl us-settle --start 2026-11-22 --end 2026-12-06 --products eth-5m,sol-5m,xrp-5m --rps 4`
   then `uv run pl us-census --product eth-5m --start 2026-11-22T00:00 --end 2026-12-07T00:00`
   (and sol-5m, xrp-5m). Sides before Dec 6 are tick-rule (77%, known bias).
3. Decisions for the user: adopt Gemini's 14-day stop clock for BTC 5m (gate 1, a free feed that
   beats our cancel to a venue jump, already fails); buy CME BTC futures history (a few dollars)
   for the last feed-rescue check; commit and push the branch.

## Handoff (2026-12-07, ~16:40 UTC)

**Where we are.** Four short live pilot runs today on BTC 5m under the $10 guard: 12 fills, P&L
-$0.18, cash $34.8236, account flat with no open orders. Mechanically sound after six live-found
fixes (expiry-check lag, quote churn, rate limit, cancel-all race, short-margin cash, halt vs
flatten). Profitability unknown: too few fills; 5 s markouts lean negative (adverse selection in
trends). Branch `pre-pilot-audit`, 14 commits ahead of `main`, not pushed. All 758 unit tests
and 71 fault drills pass.

**Next, in order.**
1. A 1-hour live run to get fills:
   `caffeinate -dims uv run pl us-live --live --duration 3600 --ui-port 8765 --flatten-on-stop`
   (no clock step needed now: chrony). Watch it with `python3 -u ops/watch/watch_live.py`
   (fills, rejects, latched halts, crashes; K1/K3 noise only in a 2-min heartbeat) and
   `python3 -u ops/watch/watch_rate.py` (requests/s per minute, any 429). After it:
   `uv run python scripts/collect_run.py`, read `data/live_us/runs/live/<run>/report.txt`, add
   the row below.
2. Small fixes queued: ~~K7 should time the venue only~~ (done Dec 7: wire time from the
   client, limiter wait logged as `wait_ms`); the dashboard's old "Session P&L"
   marks a position with no mid at 0 (use the Portfolio strip's marking); K3 trips several times
   a run (in-process nowcast residual 0.8 to 0.9 bp vs 0.67 bp in research): find out why.
3. Decision for the operator: raise K12 from 5 ms to ~20 ms (plan parameter; acks are ~65 ms).
4. Tape studies (Dec 7): Polymarket leads all our feeds by 0.5 to 1.5 s and venue-only moves do
   not revert (`docs/results/leadlag_fair_filter_20261207.md`): the overshoot idea is dead and
   the strongest evidence yet against quoting from our feeds. Round 4 to Gemini drafted.
   Gemini's review came back (`gemini_resp.md`); verdict per item in
   `docs/results/gemini_review_assessment_20261207.md`. Its main premise (we join a 450-deep
   touch) is wrong: we rest 2 to 3 ticks back. Accepted items become offline tests on recorded
   data; nothing changes live settings until one passes.
5. Push the branch and open a PR when the user asks.

**How the user wants to work.** Short prose updates like a colleague in a meeting (global
CLAUDE.md "Communication"); stay quiet while monitoring unless something needs them; ask before
stopping a live run unless they have said to stop if needed; build risky order-path code
yourself, delegate only isolated work to subagents and review it; run a short paper session
after any order-path change.

## Current performance and KPIs

Updated after every run from its `report.txt` (`scripts/collect_run.py`). The first table is
the running total for live; the run tables keep one row per run, newest first. Gate
thresholds are in `scripts/pilot_report.py`; at pilot sizes most read `insufficient-n`.

**Live totals (venue cash $35.56 after run 31204, 2026-12-09 4:45 PM ET; Dec 9 live win share of traded windows 25/46 = 54% before the lock + ramp, 33/45 = 73% with it (runs 23475, 31204; -$0.49 together, avg win ~+$0.06 vs avg loss ~-$0.21); detail below as of 2026-12-08, 16 runs):** 510 fills (2 K9 ghosts on Dec 8 excluded), venue cash
$31.9602 before the 23:50 window settles (long 1; -$3.05 since the first run's $35.0136; -$4.02 in run 27707, -$0.87 in run 37863, -$1.86 in run 57641), app = ledger = venue on the last run, 0 rejects, 0
429s since the rate fix. Halts: K9 twice (cancel-all bug; REST positions lag, both fixed), K11 five
times (all fixed).

| Run (live) | Code | Min | Placed | Fills | Uptime | Quote life p50 | Ack p50/p95 ms | Req/s | P&L | Stop |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261210T101611Z-1409` | `aa1765b`+; lock + ramp; band A/B on odd windows | 120 | 155 | 42 | 0.072 | - | 54/88 | - | **-$0.05 venue** ($36.38 to $36.33) | duration, clean: no latched halts, 0 mismatches, 0 stage errors; only 9 windows traded, because the venue listed no crypto 5m windows from 6:00 AM ET; 4 of 9 won, mean -0.6c |
| `20261210T081456Z-97689` | `aa1765b`; lock + ramp; band A/B on odd windows | 120 | 631 | 135 | 0.101 | - | 55/84 | - | **-$1.18 venue** ($37.56 to $36.38; app -$1.19) | duration, clean: no latched halts, 0 mismatches, 0 stage errors; 24 traded windows, 15 won (62%), mean -5.0c, avg win +6.1c, avg loss -30.0c; arm A -11.0c over 10 windows, B -0.7c over 12 |
| `20261210T061405Z-94567` | council-reviewed Gemini fix, `aa1765b`; lock + ramp; band A/B on odd windows | 120 | 593 | 184 | 0.090 | - | 57/92 | - | **+$0.01 venue** ($37.54 to $37.56; app -$0.13, the gap is the unscored last window) | duration, clean: no latched halts, 0 mismatches, 0 stage errors, no flatten retries; 24 traded windows, 18 won (75%), mean -0.5c, avg win +5.5c, avg loss -22.2c; arm A lost $0.81 over its first 5 windows; band A/B after 4 runs: A 47 windows -0.5c [-4.4, +2.9] (worst-10% -30.4c), B 49 windows +3.8c [+2.3, +5.2] (worst-10% -6.6c) |
| `20261210T035649Z-83681` | Codex audit fixes, `025ba1d` (pre Gemini fix); lock + ramp; band A/B on odd windows | 120 | 487 | 156 | 0.071 | - | 57/94 | - | **+$1.06 venue** ($36.48 to $37.54; app +$1.00, ledger +$1.05) | duration, clean, no latched halts, 0 mismatches, 0 stage errors; 24 traded windows scored, **23 won (96%)**, mean +4.2c; avg win +$0.05, one loss -$0.22; last window flattened at the stop, outcome not yet recorded; band A/B after 3 runs: A 36 windows +0.6c (sd 10.5c, worst-10% -24.3c), B 36 windows +4.1c (sd 4.6c, worst-10% -3.8c) |
| `20261210T015556Z-60511` | Codex audit fixes (both waves); lock + ramp; band A/B on odd windows | 120 | 481 | 102 | 0.086 | - | 62/96 | - | **+$0.16 venue** ($36.32 to $36.48) | duration, clean, no latched halts, 0 mismatches; 24 traded windows, 18 won (75%); avg win +$0.04, avg loss -$0.11; worst window -$0.18 |
| `20261209T235533Z-50290` | lock + ramp; band 0.28-0.44 A/B on odd windows | 120 | 415 | 121 | - | - | - | - | **+$0.66 venue** ($35.66 to $36.32) | duration, clean, no halts; 23 traded windows, 22 won (96%); avg win +$0.05, avg loss -$0.39 (one loss); arms not read until 60 traded windows each |
| `20261209T215453Z-39774` | lock + ramp, fast nowcast, model-weight A/B (History tab code) | 120 | 503 | 162 | - | - | - | - | **-$0.15 venue** ($35.81 to $35.66) | duration, clean, no halts; 22 traded windows, 18 won (82%); avg win +$0.07, avg loss -$0.37: the big-loss pattern the band targets |
| `20261209T214609Z-38779` | same posture | 8 | 50 | 13 | - | - | - | - | +$0.25 venue ($35.56 to $35.81) | STOP by Claude at a flat window boundary (4:54 PM ET) to load the History tab code; 1 window, won; next run `20261209T215453Z-39774` |
| `20261209T194524Z-31204` | same as 23475 (lock 1c + ramp 8c, fast nowcast, model-weight A/B) | 120 | 724 | 167 | 12% | - | 65/101 | - | **-$0.28 venue** ($35.84 to $35.56; app = venue) | duration, clean, no halts; 23 traded windows, 17 won (74%); avg win +$0.06, avg loss -$0.21 (worst -$0.37); settle markout -0.2c [-1.0, +0.7] |
| `20261209T173658Z-23475` | `[live]` + lock 1c + close ramp 8c, fast nowcast, model-weight A/B (odd 0.25), `a531366`+ | 120 | 379 | 93 | 7% (was 26%: the lock idles won windows) | - | 66/111 | - | **-$0.21 venue** ($36.05 to $35.84; app +$0.14 on 21 settled windows) | duration, clean, no halts; 22 traded windows (incl. 19:35, stopped mid-window flat at -$0.35), **16 won (73%)**, worst -$0.42; wins small (+2 to +13c) as the lock ends them early, three losses of -$0.14 to -$0.42 decide the sign; markouts 5 s +0.5c, settle +0.2c [-1.3, +1.6] |
| `20261209T153600Z-2659` | `[live]` + `fast_nowcast = "main"` (A/A), `6b4f9bc` | 120 | 1320 | 271 | 26% (two-sided 16%) | - | 65/101 | - | **-$0.70 venue** ($36.75 to $36.05; app -$0.73) | duration, clean; 22 of 24 windows traded, 9 up (41%), worst -$0.56, 3 odd-fill windows; K11 latched twice on price-improved T-90 flattens (11:03 auto-released, 12:08 cleared by Claude; fix `9f76e15` loads next start); markouts 1 s +0.1c, 30 s -0.9c [-2.2, +0.3], settle -0.2c [-1.0, +0.5]; 5 post-only rejects |
| `20261209T132556Z-69838` | `[live]` band exception + T-90 flatten, `9ef1910` | 120 | 1746 | 265 | - | - | 91/115 (p95/p99) | - | **+$2.36 venue** ($34.39 to $36.75) | duration, clean; 24 windows all traded, 16 up (67%), worst -$0.31; 7 flattens; K11 latched once (maker-filled flatten booked a taker fee, cleared; fixed in PR #6); settle markout positive |
| `20261209T045307Z-65977` | `[live]` band exception + `flatten_at_s = 90` (dirty) | ~28 | - | 66 | 21% | - | - | - | +$0.39 venue (app +$0.19) | STOP by the user at ~12:20 AM ET (Dec 9); 4 windows quoted, clean, no flatten needed; 5 s markout +0.7c [-0.5, +1.8] |
| `20261209T015444Z-22143` | A/B: `reduce_outside_band` on arm B (dirty) | 44 | - | 127 | 32% | - | - | - | +$1.86 venue (app +$1.53) | WIND DOWN by the user at 9:38 PM ET (02:38 UTC), flat, clean; arm A +$1.37 on 5 windows, arm B +$0.16 on 4 (noise at this n); K14 window-loss latch once in 02:20 (arm A, worst case $3.02, settled -$0.09); markouts 1 s -0.1c, 30 s +2.4c [1.1, 3.7], settle +1.4c |
| `20261208T224118Z-57641` | send-time cutoff `35e14a1` (A/A) | 70 | 554 | 124 | 0.180 (two-sided 0.142) | - | 65/100 | - | -$1.70 app on 13 settled windows; venue -$1.86 with long 1 in 23:50 unsettled (+$1 if Up) | kill file at 23:51 on the user's request ("wrap it up"), clean, 0 mismatches, 0 stage errors; windows 0, +0.67, +0.19, -0.22, -1.28, -0.34, +0.90, +0.18, +0.13, -1.04, -0.04, -0.45, +0.11, -0.51; markout 1 s -0.76c [-1.29, -0.23], 5 s -0.45c, settle -1.47c; markout breaker tripped once (-2.26c over 40 fills); 13 post-only rejects (regex matched all 13); three band traps (23:00, 23:25, 23:45) cost ~$2.8 of gross; 180 s step passed live with no pull needed; first live partial fills booked right; private WS closed by venue at max age ~49 min; `docs/results/live_aa_57641_20261208.md` |
| `20261208T194235Z-37863` | round 8 + $3 stops (A/A) | 24.9 | 182 | 41 | 0.168 (two-sided 0.138) | - | 68/97 | - | -$0.87 venue (34.69 to 33.82) | dashboard STOP by the operator, clean (flat, 0 open); windows 0, +0.22, +1.06, -0.54, -1.62, +0.01; markout 30 s +2.17c [+1.09, +3.25] but settle -2.26c: leftover 1 to 3 contracts at the 60 s stop set every window's sign; K error sd 0.11 bp; composite s_e under 0.5 on 56% of rows; `docs/results/live_aa_37863_20261208.md` |
| `20261208T174421Z-27707` | round 8 merged (A/A, own K, seeding) | 8.4 | 141 | 23 | - | - | - | - | -$4.02 venue (38.71 to 34.69) | kill file under the user's new $3 loss rule; 17:45 window -$3.59 (15 fills: long 5 at 0.82 to 0.86 in 40 s as Up slid from 0.90, index crossed K with 30 s left, Down won), 17:50 -$0.43 flat; no K9/K11, no mismatches; vol seeded (48 s old); K source ours from 17:50 (diff +0.32 bp); median s_e under 0.5 0% of rows vs composite 86% |
| `20261208T150030Z-85164` | reconcile fix (first live), dirty | 10 | 160 | 18 | 23% | - | 64 / 82 | 1.09 avg | +$0.53 app = ledger = venue | paused by operator at 15:09, STOP after the 15:05 window settled flat (no taker); 4 k3_nowcast trips, no K9/K11; requests: 2 order lookups and 35 positions reads (81211: 336 and 233), limiter wait p50 0.3 ms (was 181); markouts 5 s +0.1c, 30 s -4.3c, settle +2.9c (2 windows, too few) |
| `20261208T052827Z-81211` | same as 77893 (reconcile fix not yet in) | 27 | 207 | 63 | 21% | - | 61 / 82 | 1.07 avg | +$1.63 venue = ledger (app +$2.14 omits 05:50, short 3 at the stop, Up won: about -$0.51) | dashboard stop, flat; FLATTEN found nothing to close; 12 k1_feed and 6 k3_nowcast trips, no K9/K11; markouts 5 s -0.7c, 30 s +1.6c, settle +3.7c (5 windows, all intervals span 0) |
| `20261208T045750Z-77893` | carryover fix, trend guard A/B | 26 | 196 | 48 | 18% | 1.5 s | 64 / 84 | 1.06 avg, 3.5 peak | +$0.88 (app = ledger = venue) | dashboard stop, flat; carryover booked 04:05 and 04:45 at start; risk-limit churn in 05:15 (fixed after); 30 s +2.7c, settle +1.8c (5 windows); A/B over 73487+77893: A 4 windows +$0.19, B 5 windows +$1.50 (tiny n) |
| `20261208T042707Z-73487` | trend guard A/B, new breaker | 20 | 166 | 42 | 22% | - | - | - | +$0.81 on 4 settled windows; cash -$0.41 with short 1 in 04:45 unsettled ($1 margin held) | dashboard stop; flatten refused (no touch); no K9/K11, no stage errors; 30 s +1.7c, settle +2.2c |
| `20261208T033852Z-68280` | same as previous (old breaker settings) | 30 | 183 | 36 | 19% | - | - | - | +$0.56 venue before the 04:05 window settles (app +$0.86 on 5 settled windows) | duration; flatten refused (no bid), long 3 left to settle at 04:10; no K9/K11/breaker; 30 s -2.1c, settle +2.8c (5 windows) |
| `20261208T031559Z-66676` | K9 lag fix, causal fit | 23 | 90 | 20 | 8% | - | - | - | +$0.78 app = ledger (venue at next start) | Ctrl-C; markout breaker paused quoting 03:24 to 03:39 (-1.20c over 20 fills); one reconcile timed out on the limiter during two fills (stage isolated, fills booked); no K9/K11; 30 s +1.0c, settle +3.9c (2 windows) |
| `20261208T002653Z-51490` | two-fill fix (dirty) | ~30 | 122 | 19 (+2 ghosts) | 14% | - | - | - | +$0.23 venue (app/ledger +$0.28: ghosts +$0.05) | dashboard stop; K9 00:41:52 false trip (REST positions lag, fixed after), K11 on the ghosts; 30 s markout +2.2c, settle +1.3c (4 windows); netting held on several close-out fills |
| `20261207T223754Z-40866` | pre two-fill fix | 4 | 2 | 2 | - | - | 71 / 103 | - | +$0.04 | K11 false trip (two fills in one reconcile, fixed); stopped by us |
| `20261207T174826Z-19848` | band fix, dirty | 4.5 | 31 | 12 | 21% | - | 69 / 84 | - | +$0.28 cash | dashboard stop; K11 latched 17:51:50 (venue netting, fixed) |
| `20261207T172759Z-18009` | band + K7 fix, dirty | 18 | 181 | 47 (incl. flatten) | 23% | - | 69 / 91 | - | -$0.63 cash (app -$0.32) | Ctrl-C + flatten; K11 latched 17:45:21 (venue netting, fixed). 5 s markout +1.0c [0.7, 1.5], 30 s -5.7c [-11.7, +3.2]; one whipsaw window -$1.22 |
| `20261207T161708Z-8647` | `748c565` | 7.6 | 66 | 7 (incl. flatten) | 15% | 1.0 s | 63 / 85 | 1.1 avg, 2.7 peak 60 s | -$0.19 | Ctrl-C; K11 latched 16:22 (short margin) |
| `20261207T153637Z-2854` | `8066cdb` | 15 | 48 | 4 + 1 ghost | 9% | 2.5 s | 71 / 92 | 0.55 avg, 2.4 peak 60 s | +$0.01 | duration; K9 latched 15:46:51 |
| `20261207T151459Z-356` | `4d97414` | 3.6 | 82 | 0 | 14% | 0.33 s | 75 / 110 | 2.4 avg, 5.7 peak 60 s | $0.00 | kill file (429s, K7/K8) |
| `20261207T151029Z-99286` | `de5d114` | 1.4 | 0 | 0 | 0% | - | 73 / 95 (checks) | - | $0.00 | Ctrl-C (GTD check bug) |

| Run (paper) | Code | Min | Placed | Fills | Uptime | Quote life p50 | 5 s markout c | Net c/contract | P&L | Note |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261210T023555Z-68350` | Codex audit second wave (#3/#4, #12-#17, #19, #31, #33, partial fills tracked) | 10 | - | 16 | - | - | - | - | -$0.08 paper | smoke: clean, 0 stage errors, 0 mismatches, 0 skipped orders, 0 guard blocks; 1 K3 nowcast pause (normal); flatten on stop found it flat |
| `20261210T013909Z-59215` | Codex audit fixes + index depth age (#21) | 10 | - | 10 | - | - | - | - | -$0.01 paper | smoke: clean, 0 stage errors, 0 mismatches; 3 K3 nowcast pauses (normal); Crypto.com WS returning 502, index ran without it |
| `20261210T012852Z-57710` | Codex audit fixes (#1, #2, #5-#11, #17, #18, #20, #30, #38) | 10 | - | 26 | - | - | - | - | -$0.25 paper | smoke after order-path changes: clean, 0 stage errors, 0 mismatches, 0 skipped orders |
| `20261209T164207Z-18242` | `lock_win_c 1` + `close_ramp_c 8` in `[live]`, fast nowcast main (`a531366`) | 15 | 49 | 10 | 8% | - | -1.0 | +1.3 settle | +$0.09 venue (app +$0.08) | smoke: lock fired (480 s "locked"), 3 windows all traded and flat; 0 stage errors, 0 mismatches, 0 exits; one K3 nowcast trip |
| `20261209T042929Z-63819` | band exception + `flatten_at_s = 90` in `[live]` (dirty) | 20 | 240 | 66 | 25% | - | -1.3 | -2.2 settle | -$1.55 ledger (venue -$1.48) | flatten check passed: fired once (04:40, short 3 bought back at 0.67 at T-89; Up won, so holding would have lost ~$1 more), no quotes in the zone (204 rows); K14 latched once at $3.04 worst case; K11 latched on a +$0.07 paper fee gap (paper venue doesn't charge the taker fee the app books), released |
| `20261209T005041Z-18438` | `reduce_outside_band` on arm B (`--ab`, dirty) | 60 | 680 | 88 | 28% | - | -0.4 | +3.1 settle | +$2.14 ledger = venue (app +$2.44) | clean: 0 stage errors, no kill switches, 1 reject; reduce-only quoting fired (173 decision rows); arm A +$1.69 on 6 windows, arm B +$0.75 on 6 (noise at this n); mechanics check passed |
| `20261208T220505Z-54150` | send-time maker cutoff (`35e14a1`) | 30 | 314 | 78 | 25% | - | +0.1 | +0.9 | +$0.55 paper (app +$0.66; venue gap is the open 22:30 short: +$0.89 cash less $1 margin) | clean smoke: 0 stage errors, 0 mismatches, no K9/K11, 0 taker exits; 0 maker orders inside the last 60 s, 0 send-time refusals (decision check caught all); 3 resting bids pulled by the late budget at 115 to 108 s, all canceled clean; no resting quote breached at the 180 s step itself this run (codex's drill case still unexercised); start mismatch was a paper-only ledger carryover from run 49356 (settled ledger-only, +$1 ledger vs venue) |
| `20261208T210537Z-49356` | late ramp + flat-gamma exits + paper precision fix (`c016a02`) | 30 | 479 | 90 | 36% | - | +0.1 | -1.7 | -$1.52 paper | clean: no K9, no mismatches, 0 taker exits, 6 windows quoted; 73 late-budget blocks; position at the 60 s stop 0, +1, -1, 0, +1, +2 (mean 0.83 vs ~1.4 live); quotes visibly sold down late (21:15 crossed zero a dozen times) |
| `20261208T203005Z-46299` | late ramp (`a14e9d6`) | 30 | 57 | 16 | 5% | - | +0.6 | -11.0 | -$1.32 paper | K9 false trip at 20:32:24 (paper venue wrote positions with 6 digits; fixed `c016a02`), halted 27 min; one window, long 2 into a Down settle |
| `20261208T172137Z-24070` | round 8 final, `tick_floor_ms` 10 and `parallel_sides` on (config restored after start) | 7 | 91 | 7 | - | - | - | - | +$0.04 paper | smoke: vol seeded at start (age 8 s, coverage 0.997, HAR active from the first print); no mismatches or stage errors; composite shadow s_e median 0.45 bp vs median-nowcast 0.60 (892 of 901 rows), as the replay found; 18 create pairs sent within 20 ms; ~21 loops/s vs ~18 with the fixed sleep |
| `20261208T171044Z-21684` | round 8 waves 1 and 2 (A/A labels, own K) | 10 | 93 | 13 | - | - | - | - | +$2.05 paper | smoke: no mismatches, stage errors, K9/K11; both arms ran (A 562, B 427 decision rows); K source `ours` once our grid covered K (diff +0.02 and +0.105 bp), `venue` on the mid-window first window; 5 post-only rejects counted; vol seeding refused (last print 17 s old, limit was 5 s: fixed to 90 s); startup watchdog 6.8 s during the venue checks |
| `20261208T041229Z-72572` | trend guard (A/B arm B), new breaker settings | 10 | 154 | 41 | - | - | - | - | - | check: both arms ran (A 662, B 463 decision-seconds); guard blocked bids 33 s and asks 117 s, arm B only; no mismatches, stage errors or rejects |
| `20261208T030142Z-65381` | K9 REST-lag fix, causal fit, ghost correction | 10 | 77 | 18 | - | - | - | - | -$0.42 | pre-pilot check: no K9/K11, no mismatches or stage errors; only K1/K3 pauses |
| `20261207T235252Z-47416` | 1h build (`--asset xrp --horizon 1h`) | 10 | 67 | 0 | 20% | - | - | - | $0.00 | smoke: finds 1h windows, no errors or mismatches; 428 s waiting for a suitable book (the 23:00 window was decided), K1 1 s book-age pauses ~25 s |
| `20261207T224512Z-42283` | K11 two-fill fix | 5 | 2 | 0 | - | - | - | - | $0.00 | smoke: clean; fix not exercised (no fills) |
| `20261207T164228Z-13124` | K7 wire-time change | 4 | 20 | 4 | - | - | - | - | +$0.18 app | smoke: clean for K7; 1 fill unbooked (paper id collision, fixed) |
| `20261207T205730Z-32366` | alt mode, SOL | 60 | 356 att | 15 | - | - | -1.9 | -10.9 settle | -$0.28 | clean hour; jump pause 6c/40c |
| `20261207T205728Z-32352` | alt mode, ETH | 60 | 180 att | 17 | - | - | +0.1 | -7.9 settle | -$0.99 | clean hour |
| `20261207T205726Z-32338` | alt mode, XRP | 60 | 215 att | 14 | - | - | -1.5 | -3.5 settle | -$0.73 | clean hour |
| `20261207T160827Z-7706` | `5bc99f8` | 4 | 6 | 2 | - | - | - | - | - | smoke: clean, flat at stop |
| `20261207T160030Z-6669` | `1310211` | 4 | - | 2 | - | - | - | - | - | smoke: spurious late_fill (fixed) |
| `20261207T152043Z-1421` | `f620d03` | 10 | 166 | 20 (19 ct) | 29% | 1.06 s | +2.2 [1.9, 2.6] | +2.9 [1.2, 5.9] | +$0.55 app | 2 windows; paper fills optimistic |

## Polymarket US venue (seen on the wire)

- 2026-12-10 6:00 AM ET (11:00 UTC): **no crypto 5m Up/Down window listed after 10:55 UTC.** Slug lookups for BTC, ETH, SOL and XRP 5m return 404 (`us-record` logged 304 lookahead misses by 6:46 AM). The open crypto listing has no `updown-5m` market on its first page. The markets socket stalls with no frames for 60 s and reconnects, and the raw hour file is 1.2 MB against 171 MB the hour before. Dec 9 had all 288 windows, so this is not a daily schedule. It is unscheduled, like the Dec 6 22:44 UTC halt. Live run `20261210T101611Z-1409` sat idle without error (calendar: next window not listed).

- **2026-12-09 · The combo taker fee change moved to Dec 11, 1:00 PM ET** (was Dec 10), and the fee page now
  says the 70% API taker rebate covers the new combo term. Combo only; single-market Up/Down fees unchanged.
  Docs re-approved by Claude at 2:45 PM ET (`pl check-docs --approve`) after the start check blocked run 3.

- **2026-12-08 · Fee page changed (approved 22:41 UTC).** From 1:00 PM ET Dec 10 the combo taker
  fee adds `0.60 × p^8 × C × p × (1 - p)`; straights unchanged, and we never trade combos. The API
  taker rebate (70%) still "runs through December 31, 2026", but the line "We intend to extend the
  program" was removed: plan for it to end (`[live] taker_rebate_end` already refuses after it).
  Caught by `us-live`'s start-up doc check, which refused the A/A launch until `pl check-docs --approve`.

- **2026-12-08 · The markets WebSocket caps open subscription requests at 10 per connection.** The
  11th open request gets "max subscriptions per connection reached"; the cap counts requests, not
  slugs (112 slugs in one set accepted, 116 refused), trade and book requests count together, and an
  unsubscribe frees a slot. 25 refusals on Dec 8 (00:23 to 16:23 UTC), none Dec 6 to 7: the 1h and 1d
  products added Dec 7 pushed one socket to 12 to 13 open requests (trade requests open 10 min before
  a window, so each lives ~17 min). Refused requests stayed in the resend list and were refused
  again at each reconnect. Fix (built, not yet running): `recorder/us_stream.py` shards over up to 4
  connections of at most 10 requests, BTC 5m first on connection 0, and logs and re-places a refusal
  (`subscribe_rejected` / `subscribe_retried`); Dec 8 replays need 3 at peak. VERIFY: whether the
  venue caps sockets per key (the live app opens 2 market sockets on the same key). The other half
  of the Dec 7 to 8 gaps is the Mac sleeping: 111 `gap` events despite `caffeinate -i`.

- **2026-12-08 · Post-only rejections are asynchronous; the taker fee is 0.11.** (1) A crossing
  post-only create returns HTTP 200, then a private frame `ORDER_STATE_REJECTED`,
  `ORD_REJECT_REASON_EXCHANGE_OPTION`, "Order may participate but not initiate in the market"
  (34 on Dec 8, 2 on Dec 7). The app counts post-only rejections only on a 4xx and ignores
  private frames for ids it hasn't stored yet, so the post-only breaker has never seen one. (2)
  The Dec 7 17:47 taker flatten (2 at 0.62) was charged $0.05: 0.11 x C x p(1-p), the market's
  `feeCoefficient`, not the documented API Theta 0.0695 ($0.03). This settles that VERIFY item; the
  70% rebate hasn't been seen credited yet. The app still uses 0.0695 for exits and fees, and the
  tail-taker $0.00-fee band is p <= 0.048 / >= 0.952, not 0.078. Both found by Gemini's
  post-pilot audit, checked in `docs/results/gemini_post_pilot_audit_check_20261208.md`.

- **2026-12-08 · Direct access (Institutional API) is for entities, not individuals.** Docs
  (`trader-guide/onboarding.md`): entity account with ECP status and a signed Participant
  Agreement, apply at institutional.polymarketexchange.com/register (1 to 3 business days).
  Tier 1 has gRPC but no FIX and 30 req/s order entry; FIX needs Tier 2, a 0.075% trailing
  30-day volume share. FIX over AWS PrivateLink in use1 zones (likely us-east-1, inferred); no
  colocation or access fees documented; no Cloudflare mentioned.
- **2026-12-07 · Longer crypto markets are live: 1h and 1d Up/Down for all four coins, plus
  hourly/daily/weekly Above/Below and Range ladders** (~1,500 crypto markets; list with
  `GET /v1/markets?categories=crypto`, the unfiltered listing is mostly sports). 1h windows are
  hour-aligned; 1d windows run 22:00 to 22:00 UTC (17:00 ET). In Time & Sales since at least Dec 4.
  Dec 4 to 6: BTC 1h ~$47k a window ($1.1M a day), Roll spread ~1c like 5m; BTC 1d ~$51k a day;
  ETH/SOL/XRP 1h $0.4k to $1.4k a window with Roll spreads 3 to 4c. `us-record` now records
  1h and 1d (config `[record] horizons`, restarted 23:35 UTC); its lookahead aligns 1d to
  00:00 UTC, so 1d windows are found through the listing instead (harmless misses).
- **2026-12-07 · A 15m window and its third 5m window settle on the same number.** All 2,125
  settled pairs (BTC, ETH, SOL, XRP) have identical `settlementPrice`, so K15 < K5 means Up15 >= Up5
  always (0 violations). The books respect it to within fees: net-positive strict inversions in
  2 to 5 of ~55 W3 windows per coin, mostly 1 to 2c and under 1 s, dK under 2 bp. Not an edge at
  our speed (`scripts/r7_w3_parity*.py`, round 7 in `docs/results/gemini_review_assessment_20261207.md`).
- **2026-12-07 · Alt books reprice with BTC 5m, not after it.** On ~1,600 BTC 5m jumps of 4c+,
  ETH/SOL/XRP 5m mids show 45 to 67% of their 1 s move at t0 and 82 to 94% by +100 ms
  (`scripts/r7_btc_alt_lead.py`). A BTC-jump pull on alts cannot beat it; no cross-asset lead.
- **2026-12-07 · New windows open already priced.** BTC 5m mid at t = 1 s tracks our model (corr
  0.97, mean gap 1.9c) though 60% of windows open 4c+ from 0.50; no rollover-K edge
  (`scripts/r7_rollover.py`).
- **2026-12-07 · The venue nets opposite positions in a market, releasing short margin.** A bid
  (BUY_LONG) that fills while we are short moves `currentBalance` by -p and releases $1 of
  `marginRequirement` per contract, so cash moves +(1 - p), not -p; likewise an ask that fills
  while long is +p. Both K11 latches on Dec 7 were this (runs `20261207T172759Z-18009`: short 1,
  bid filled at 0.79, margin 1 to 0; `20261207T174826Z-19848`: short 2, bid at 0.10, margin 2 to
  1), each exactly +1.00. Fixed: fill cash flows follow the position before the fill
  (`position_flow` in `strategy/live/cash.py`; the paper venue nets the same way; a bust
  reverses exactly the flow its fill booked). Gemini round 1 flagged netting (item 9.4).
- ~~2026-12-07 · The venue credits a settlement before our lookup books it (K11 on run
  `20261207T172759Z-18009`).~~ Wrong: that trip was netting (above); the settlement 280 ms
  later was a coincidence. The cash model still accepts a payout of an ended, unbooked window as
  pending (harmless; the case itself is unverified).

- **2026-12-07 · A short is booked as a sale plus margin.** BUY_SHORT at 0.21 credited +0.21 to
  `currentBalance` and set `marginRequirement` to 1.00; `buyingPower` = balance - margin.
  Closing it (SELL_SHORT at 0.01) released the margin. Our cash is now `currentBalance -
  marginRequirement`, which moves by -(1 - p) on a short as the models assume. Run
  `20261207T161708Z-8647` tripped K11 on the old reading (+1.00 unexplained).

- **2026-12-07 · Cancel-all lists orders that already filled.** `POST /v1/orders/open/cancel`
  returned `canceledOrderIds: ["E6831VF055PA"]` 14 ms after that order had filled (private
  `EXECUTION_TYPE_FILL` at 15:46:49.005). Never treat that list as "no fill": look up
  `cumQuantity`. Live run 3 missed the fill until K9 caught it. Fixed: listed orders stay
  tracked as cancel-acked, a 404 lookup falls back to the private frames' `cumQuantity`, and
  dropped orders are kept 30 s so a trailing fill report is still booked (a K9 ghost covers
  them, so nothing is booked twice).
- **2026-12-07 · A short shows as negative `netPositionDecimal`** (`-1.0000`, `qtySold` 1) in
  `GET /v1/portfolio/positions`. Settles the VERIFY.
- **2026-12-07 · Settlement P&L in the ledger and on the venue agree to the cent** (run 3:
  -$0.04 and +$0.05 by window, venue balance +$0.01).

- **2026-12-07 · The rate limit that bites is Cloudflare's, at about 5 req/s sustained.**
  `429` "Error 1015: You are being rate limited" on `GET /v1/orders/open` after ~345
  requests in 60 s and ~100 in 10 s; the docs say 20 to 25 req/s. Window and scope (per
  key or per IP) unknown. Client now capped at 4 req/s. `docs/results/pilot_live_20261207.md`
- **2026-12-07 · `GET /v1/order/{id}` lags the book.** It returns 404 right after a create and
  right after a cancel, and read `ORDER_STATE_NEW` 160 ms after the order had expired. The
  private WebSocket is timely (it carried `EXECUTION_TYPE_EXPIRED` 2 ms after expiry). Never
  judge an order's final state from one REST read.
- **2026-12-07 · Good-till-date orders expire by themselves,** about 2 ms after `goodTillTime`
  (state `ORDER_STATE_EXPIRED`). Dead-man quotes work.
- **2026-12-07 · Short orders carry the Up price** (convention "yes"): post-only BUY_SHORT at
  0.97 rested with the book at 0.91/0.92, at 0.03 was rejected; the echo shows
  `ORDER_SIDE_SELL`, `OUTCOME_SIDE_NO`.
- **2026-12-07 · Resting bids do not reduce `currentBalance`.**
- **2026-12-07 · Another maker improves on our quote within milliseconds,** 81 of 82 times in
  live run 2. Chasing the touch is a losing game at our latency.
- **2026-12-07 · Order acks are ~75 ms p50, ~110 ms p95** from this Mac when not throttled;
  they degraded to ~700 ms p95 while we were being rate limited.
- **2026-12-06 · `priceToBeat` is a money object** (`{"value": "46616.35", "currency": "USD"}`),
  not a number. Test fakes must use wire shapes.
- **2026-12-06 · The REST book served one stale snapshot for minutes;** books come from the
  markets WebSocket only.
- **2026-12-06 · Crypto Up/Down markets can halt without notice** (all of them from 22:44:50
  UTC on Dec 6).

- **2026-12-08 · Instrument scan: no proven edge anywhere; BTC 1h is the cheapest next test.**
  Two full Time & Sales days (every US market) plus crypto books (`docs/results/instrument_scan_20261208.md`,
  `scripts/instrument_scan/`). Shortlist: (1) BTC 1h, 1 c spread, census settle +0.38 c [-0.32, +1.07],
  45 windows, tick-rule; Gate A of `docs/plan_1h_test.md` needs only the Dec 9 to 10 files. (2) NFL/CFB
  game-winner moneylines: $15M and $6.5M a day, calm (4 to 6% of volume before a 3 c jump), but
  80 to 93% in-play, only 6 to 13 settled games, and no fair value (licensed odds needed; The Odds
  API allows research use, SportsDataIO needs a commercial licence). (3) NFL/NBA spreads and totals,
  mostly pre-game but about $1k to $3k a day per market. Ruled out: BTC 15m (-0.08 c, 183 windows, 96% one
  tick), SOL 15m, thin tennis/esports (17 to 33% of volume before jumps), the 15m-vs-5m parity
  trade (inversions below the 0.11 two-leg gross fee; taker anyway). Sports are 51 to 61% of US
  notional; `crossd-` hashed markets are 15 to 17% and not on the public endpoint. Its power
  numbers are census budgets, not our own P&L (see the report's lead's check).

## Our app (lessons from runs)

- 2026-12-10 6:50 AM ET: PR #9 (`feat/consistency-research` to main) passed CI and is merged (`425eebb`). Merging left no live code unmerged. Decision: no new live run after `20261210T101611Z-1409` ends at 7:16 AM ET. The night's chain is over, and the venue has listed no crypto 5m windows since 6:00 AM ET, so a run would only idle.

- 2026-12-10 5:15 AM ET: **band A/B readout at 60 windows per arm** (`docs/results/band_ab_live_20261210.md`). Arm B (band 0.28 to 0.44) beat A in all 5 runs: B +2.9c per window [+0.05, +5.0] with 90% won, A -2.0c with 75% won; difference +4.9c, run-block CI [+2.2, +7.4]. B also cuts the tail (worst-10% -15.6c vs -42.5c). Decision: keep the A/B running unchanged and recommend B for both arms to the user. Switching both arms is a live strategy change, and B's own lower bound is only at zero. Overnight live P&L since 10:56 PM ET: +$1.06, +$0.01, -$1.18.

- 2026-12-10 ~1 AM ET: council review of the Gemini fix (codex only; agy out of quota). Codex held it with 8 findings. 5 were real and are fixed in `aa1765b`: any 5xx on a create is now unknown state (a Cloudflare 520 used to count as a plain reject, so a flatten retry could sell twice); an automatic flatten checks for halts after its own reconcile and before every piece (the operator FLATTEN still works under a halt); a reducing quote or exit is checked against the position at send time, so it can't turn into BUY_SHORT on a flat book (the diff's `_q_now` switch had made that reachable); the operator's latest PAUSE or RESUME during a flatten wins. The other 3 err toward a halt and are recorded, not changed (`docs/results/gemini_audit_triage_20261209.md`). Paper smoke `20261210T060211Z-93945` was clean; live `20261210T061405Z-94567` started 1:14 AM ET on this code.

- **2026-12-09 11:30 PM ET · Band B rerun on the fixed sim (lock latch, 1 h block bootstrap;
  `scratchpad/bench_fixed/run.log`, session 060626725980).** Unchanged: explore +4.6c, confirm diff +3.2c [block
  +0.5, +6.4], own confirm mean -0.03c, so still no promotion by rule (it stays an A/B arm only). Layered on band B,
  none fixes the mean: longshot-only opens (win share 52%), add gate 5c (-0.31c), delta cap 3c (trades 11 of 122
  windows), q_max 3 (a no-op: identical rows), ramp on losing only (-0.47c). Live arm B so far +4.0c a window on 24
  (sd 5.2c) vs the sim's -0.03c: the sim reads B much worse than live, a gap to calibrate before trusting either.
  Calibrating arm B needs the Dec 10 trading day's Time & Sales (B-arm live windows all fall on it; ~6:30 PM ET Dec 10).
  Second bench (`scratchpad/bench_band2`): band edges 0.30-0.44 (-0.08c), 0.32-0.44 (explore FAIL), 0.28-0.42
  (-0.43c); on band B: ramp 4c (explore FAIL), ramp 12c (-0.31c), lock 2c (-0.16c), flatten at T-120 (explore FAIL),
  **c0 0.01: confirm diff +3.5c [block +0.5, +6.7], own mean +0.28c**, but win share on both-traded windows 67% vs
  70% fails the rule. Decision: no new arm; c0 on band B goes to a finer bench (0.0125, 0.015, 0.02).
  Third bench (`scratchpad/bench_c0`): c0 0.0125/0.015/0.02 on band B fail explore (win share on both-traded
  windows falls); c0 0.01 + lock 2c fails explore. **Band 0.30-0.44 + c0 0.01 ("C1"): explore PASS +3.2c, confirm
  diff +4.2c [block +1.6, +7.2], own mean +0.99c, win 68% vs 66% overall but 68% vs 69% on both-traded windows**, so
  FAIL by 1 point on that one test. Decision (11:50 PM ET): no promotion and the search stops here (~19 variants
  were tried against the Dec 8-9 confirm days, so the best of them is biased up). **Pre-registered holdout for C1:
  Dec 10 trading day, once its Time & Sales is out (~6:30 PM ET Dec 10), same rule (own mean > 0, paired diff block
  lower bound > -1c, win share on both-traded >= base).** If it passes there, it may replace arm B's params as an A/B
  arm, never all windows.
- **2026-12-10 12:06 AM ET · Paper smoke of the Gemini-fix code (HEAD `218365d`, run `20261210T044556Z-90274`,
  20 min): pass.** 0 stage errors, no K9/K11, no Traceback, 19 placed, 8 fills; one 6.8 s watchdog tick in the first
  7 s (startup seeding) and one K3 nowcast trip that cleared in 4 s. Next live run goes on this code once the
  council review is read.
- **2026-12-09 11:40 PM ET · Windows unsettled at the stop are now scored (`10ab0b8`).** The app writes
  `window_result` only for windows that settle while it runs, so each run's last window (often the one flattened
  at stop) was missing from win share and mean. `pilot_report.py` now reports "traded windows" with those rebuilt
  from fill rows and the recorded outcome (`data/us/btc-5m/markets/`), using the app's formula. Check: on the last
  8 runs, rebuilt P&L equals the app's on every app-scored window (max diff 0.0) and outcomes agree 100%. 5 of 8
  runs had one such window. Decision: score offline, not in the app (the app must not wait for settlement at stop).
- **2026-12-09 11:30 PM ET · agy's lead "toxicity_pull halts both sides before the reduce_only filter": true in
  code, kept by design, no change.** `_decide` returns on the pull before the reduce-only/lock filter, so a locked
  or out-of-band window loses its reducing quote for that second. But the exit manager still runs (`exit=ext` is
  passed on that return), the pull lasts only while the 1 s move is above p90, and the reducing side is the one a
  toxic taker would lift during the move. `toxicity_pull = false` in `config/live_us.toml`, so it is inert live.
  Revisit only if the pull is turned on.
- **2026-12-09 · Gemini full audit (24 findings; `docs/results/gemini_audit_triage_20261209.md`).** Checked
  against code and data first: #7 (stale exchange books in the proxy) refuted on live data (7 of 7 venues in 9,320 of
  9,331 rows). Real money-path gaps fixed: the T-90/wind-down flatten retried only on "refused" (a send failure or a
  cancelled remainder left the position to settle; now up to 5 retries 1 s apart, never with an unknown create), and
  any halt blocked it (K3 nowcast trips 90 times in the last 90 s on Dec 9-10; K3 and K14_WINDOW no longer block);
  one cash check per read; K11 auto-release refuses past the residual limit; flatten re-reads the touch per piece and
  stops when a send neither rests nor fills; carried windows out of the summary, breakers and History; roll reconcile
  backs off 1 s; RESUME during a flatten is kept. Sim now latches the win lock like live. Bench confirm gates on a 1 h
  block bootstrap (the day-block CI had 1 to 2 days). Alt/1h no longer inherit BTC 5m's flatten, lock, ramp and A/B.
  Lesson: Agent worktrees start from `main`, not the working branch; three of six agents began 61 commits behind.
  Merged on the branch (1,257 tests); not live until the council has checked the app diff.
- **2026-12-09 · Bench of band B, q_max 2, c0 0.015 (`scratchpad/bench_qmax/run.log`).** Band 0.28-0.44 passes
  explore (+4.6c) and confirm diff (+3.2c, window CI above 0) but its own mean is -0.03c, so no promotion by rule; it
  stays the live A/B arm. q_max 2 adds nothing; c0 0.015 + close_inside 1 fails explore win share.
- **2026-12-09 · Sim vs live on the same windows (Dec 9 trading day, 115 windows live traded; `scripts/sim_live_calib_20261209.py`,
  `reports/sim_live_calib_20261209_base.md`).** Live +1.40c a window, faithful sim (base posture, live cadence, no
  queue credit) -1.07c; live minus sim +2.5c [-3.0, +7.8], not significant, so the post-audit sim is not shown to be
  too harsh on the windows live trades (the -3.2c confirm mean is over every window, many live never trades). Per
  window the sim is a weak predictor (correlation +0.23) and fills fewer (6.1 vs 9.1 a window, mostly in the early
  runs on older postures; on the current posture's runs 23475/31204 they are close, 4.0/7.3 live vs 5.3/4.7 sim).
  Queue credit on changes nothing (6.5 fills, -1.16c). Use: sim results are paired-comparison evidence, not P&L
  forecasts; mean-level claims need live.
- **2026-12-09 · Codex audit, second wave (agents A and B, reviewed by the lead).** Live app: #3, #4, #12-#17, #19,
  #31, #33 fixed (`tests/unit/test_audit_live_recon.py`). Biggest real one: the venue reports partly filled live
  orders as `ORDER_STATE_PARTIALLY_FILLED` (2,195 times in our raw logs) and the old suffix test on "FILLED" treated
  it as terminal, so partly filled orders were dropped from tracking while their rest still sat on the book. #12 as
  the agent wrote it (accumulated gaps over the 2c tolerance latch K11) would have halted on routine cent rounding;
  the lead gave it its own limit, `k11_residual_usd = 0.25`, and kept W2-11's one auto-release. Not fixed: #14
  price improvement in the ledger (needs per-execution prices), K14 ignoring unposted debits. Sim/bench/recorders:
  #22-#29, #36, #37 (commit b4e7f76). **The faithful sim is harsher:** base posture confirm (Dec 8+) mean went from
  -1.5c to -3.2c a window; band 0.28-0.44 is +3.2c paired [+0.8, +5.9] over base on confirm but its own mean is
  -0.03c, so under the new rule (variant mean > 0) it is no longer promoted. It stays a live A/B, which is the real
  test. Live (~+0.4c a window over 93 windows) is now better than the sim says: the next instrument check is the
  sim against live on the same windows. Recorders still run the old code (no `avail_ms`, no SIGTERM flush) until
  restarted, which needs the user.
- **2026-12-09 · Codex full audit: 38 findings, 9 fixed tonight, the rest ranked** (`docs/results/codex_audit_triage_20261209.md`).
  Fixed (tests added, live from the next start): no automatic flatten under a halt (#1); kill file rechecked after the
  limiter wait (#2); guard position cap counts resting/pending orders (#5); send-time maker fence for the T-90 cutoff,
  halts, pause/STOP, GTD and wind-down (#6, #7, #9); a 2xx create without an order id is an unknown state (#8); one
  order-sending process per account via flock (#11); the profit lock latches per window (#30). Lesson: the decision is
  made at the start of a tick, but awaited cancels and creates can carry it past a state change; check at send time.

- **2026-12-09 · Dec 9 holdout, other reads.** (1) Lock 1c + ramp 8c vs the old posture (fixed index, old fill model):
  win share 56% -> 76% (+36% relative), mean -1.1c [-5.0, +2.7]; lock alone 75%, +0.3c. The win-share goal holds out of
  sample; the ramp's +0.9c on Dec 6 to 8 became -1.4c on Dec 9 (a wash). `reports/consistency_dec9_confirm.txt`.
  (2) Real fast-feed replay of model weight (63 windows with all feeds): weight 0.25 vs 0 -11.0c [-22.2, -1.1] on our
  nowcast feed, -1.9c on Binance.US, -3.9c on Coinbase Exchange ticks (CIs span 0). Pricing off our model is dead with
  real feeds; the +3 to +5c sim result was the feed shift (look-ahead). The live A/B was stopped unread before this.
  `reports/fastfeed_replay_20261209.txt`.

- **2026-12-09 7:00 PM ET · Dec 9 holdout read (pre-registered at 6:46 PM): band 0.28-0.44 passes, barely on the
  mean, clearly on the tail.** Fixed sim, Dec 9 (189 windows): live mean -0.08c, sd 17.9c, worst-10% mean -40.6c,
  worst -115c, win 71%; band +0.16c, sd 11.9c, worst-10% -27.5c, worst -63c, win 69%; band + mid cap 10c adds nothing
  (-0.02c). Paired Dec 8 + Dec 9: band +1.7c [-0.3, +3.9], Dec 9 alone +0.2c. Decision: live A/B of the band alone on odd
  windows (`[live.ab]`), replacing the model-weight A/B (stopped unread at 27/30 traded windows; its sim case was
  look-ahead). Read sd and worst-10% at 60 traded windows per arm, the mean at 120+. `reports/bench_dec9_holdout_20261209/`,
  `reports/tail_check_dec9_20261209.txt`.

- **2026-12-09 6:46 PM ET · Pre-registered before reading Dec 9 (the first true holdout):** variants frozen: band
  0.28-0.44, and band + cap 10c from the mid, on the fixed sim (`live_cadence`, no queue credit), paired vs live posture.
  Pass on Dec 9 = paired mean diff > 0 AND window-bootstrap 95% lower bound > -1c AND the variant's left tail no worse
  (worst-10% window mean not below live's). Win share reported, not gated (outside review; the goal's win share is
  already met by the lock). If it passes: live A/B, odd windows, band + mid cap 10c, replacing the model-weight A/B.
  On the fixed sim, Dec 7 / Dec 8: band +4.1c [+1.5, +6.7] / +3.8c [+0.5, +7.3]; band + mid cap 9c +4.0c / +3.7c
  [+0.4, +7.0]; lock off kills win share (50%). `reports/bench_fidelity_20261209/`.

- **2026-12-09 · After the look-ahead fix, band 0.28-0.44 + cap is a few cents better than live on both days, not yet
  profitable.** Fixed index, paired vs live, all confirm forced: band alone +2.0c / +1.6c (Dec 7 / Dec 8), cap 9c +1.6c /
  +3.4c [-0.3, +7.1], cap 11c +1.9c / +2.8c, neighbours +1.3 to +3.4c; win share about even (73-74% vs 75% on Dec 7);
  variants' own Dec 8 mean -0.1 to -2.0c (the fixed base is about -3.5c that day). Outside review round 2: compute the
  cap from the venue mid (no vol/nowcast dependence; built, `delta_cap_src = "mid"`), add the live requote cooldown,
  GTD refresh and no queue credit to the sim (built: `live_cadence`, `queue_credit`), judge on mean per window and left
  tail rather than win share, and treat Dec 9 as the first real holdout. `reports/bench_band_fixedindex_confirm_20261209/`.
- **2026-12-09 · Meta-labeling on ~1,400 live fills (agent POC, 200 ms embargo, walk-forward by day): dead on its
  pre-registered rule.** Tail-loss AUC 0.71-0.72 out of sample vs 0.66-0.70 for price level alone; 30 s markout R^2
  -0.69 / -0.15; dropping the worst-ranked 30-50% never lifts kept fills' 30 s markout. Live confirms the sim on the
  sign: 176 of 755 favourite fills settled below -30c vs 33 of 684 longshot. `scratchpad/metalabel_poc/`.

- **2026-12-09 · Sim audit (two agents, `scratchpad/audit_a.md`, `audit_b.md`): the band result can't go straight
  to live.** (a) Look-ahead: `extend_index` floored each 200 ms proxy calc to its second and kept the last, so second
  s carried the value at s+0.8 s; fixed (ceil), band variants re-running. (b) Dec 8 isn't a holdout (lock/ramp were
  picked on pooled Dec 6 to 8); Dec 9 is. (c) The sim's vol/nowcast are simpler than live (har5, Kalman, fast ticks),
  so the cap's z differs. (d) Calibration on 22 live windows: sim fills 3.8 vs live 9.2 a window, P&L sign agrees
  13 of 22, per-window P&L correlation 0.39; kill-switch pauses, requote cooldown and GTD aren't modelled. The sim
  ranks quote-price changes; it doesn't measure dollars. Bench now also reports win share on windows both arms
  traded, with per-variant seeds. Plan: if the fixed rerun and Dec 9 hold, A/B band + cap live on odd windows.
- **2026-12-09 · Far behind the touch (sim, pre-fix index): 8 to 10c back gives positive 30 s markouts on both days
  (+0.3 to +2.0c, CIs span 0), 118 to 264 fills a day, mean +1.0 / +0.2c a window at 10c.** Passes the review's kill
  rule but leans on the sim's weakest part, the fill model. `reports/far_back_screen_20261209.txt`.

- **2026-12-09 · First variant with mean > 0 on both days: move the band out to 0.28 to 0.44 (Up 6 to 22c / 78 to
  94c) and block opens while a 1-sd 10 s BTC move would swing Up by > 9 to 11c** (outside review's "delta cap",
  `delta_cap_c` in the sim and now the live app, off by default). Sim bench paired with the live posture, explore Dec 7 /
  confirm Dec 8: band 0.28-0.44 + cap 9c +0.9c / win 65% vs 59%, then +3.8c [+0.7, +7.0] / 72% vs 65%, mean +2.76c a
  window. Plateau, not a spike: min 0.25 to 0.30, max 0.42 to 0.46, cap 9 to 11 all pass confirm (Dec 8 diff +2.6 to
  +3.8c, mean +1.6 to +2.8c); cap 7c fails (too few windows), the old max 0.40 gains nothing, lock off loses win share.
  Other review ideas, all below the bar: favourite-only (Dec 8 -0.9c), favourite-side setback 2/4c, loss-only ramp
  (win 54%), flatten hold by |z| (+0.2c), add blocks toward K / cooldown (~-0.2c). Next: Dec 9 confirm tonight, then
  live at band 0.28-0.44 + cap 10c. `reports/bench_gemini_rest_20261209/`, `reports/bench_band_neighbours_20261209/`,
  `reports/bench_lossround2_20261209/`.

- **2026-12-09 · Band-exception variants under the lock + ramp (sim bench):** band exception off +6 win points
  (65% vs 59%) but -0.4c a window on Dec 7; close outside the band only when losing -0.7c. Kept as is.
- **2026-12-09 · Live dashboard rebuilt for reading at a glance** (same URL, http://127.0.0.1:8765/): plain-English
  status, win-rate / P&L / avg win / avg loss summary, whole-window chart with fills, clickable windows, diagnostics
  folded, and a History tab of past runs (`strategy/live/history.py`, GET /api/history, read in a thread; live from
  the next app start). Halt banners, resets and controls unchanged.
- **2026-12-09 · Direct consult replaces web-pasted prompts** (`scripts/consult.py`): one or two turns with GPT-6.2
  Astra (effort max) and Gemini 4 Hydrogen XHigh, read-only on the repo, with the live digest and idea registry
  prepended; turn 2 has each review the other and revise. Shows in the room viewer (http://127.0.0.1:8790/) as a
  `brainstorm_room_consult_*` room. Smoke 21:27 ET: both answered correctly in ~30 s; agy returned an empty turn-2
  answer once (known flake), so each call now retries once.
- **2026-12-09 · Brainstorm room v3: rooms test their own ideas** (`scripts/room_bench.py`, knob specs on the live
  posture, explore Dec 7 / confirm Dec 8+, pre-registered rule with a materiality bar; risk knobs refused).
  Memory additions now merge automatically (11 rooms' had never been merged) and every room sees a registry of all
  past ideas with verdicts. Rooms run in ~2 to 8 minutes on 9 to 10 calls. Ideas needing code go to the lead's queue;
  today the lead built and benched five (`lock_mark`, `stop_loss_c`, `add_gate_loss_c`, `open_z_gate`,
  `lock_release_z`): none passed confirm. `docs/results/brainstorm_room_v3_20261209.md`.
- **2026-12-09 · Monitor pipelines must flush per line.** Every alert armed through `| cut` stayed silent for hours
  (block buffering), including the live halt alert; now `grep --line-buffered | awk '{...; fflush()}'`.

- **2026-12-09 · Outside review (advanced model, `gemini_resp.md`) and its diagnostic: every big loss is a
  favourite-side open; one-side quoting and z gates flip sign between days.** Round trips under the live posture,
  Dec 7 to 8 (`scripts/roundtrip_decomp_20261209.py`, `reports/roundtrip_decomp_20261209.txt`): all 10 trips losing
  > 30c opened on the favourite side; favourite opens -0.45c a trip (held to settlement -2.49c), longshot opens
  +0.62c (held +1.73c); band-exception closes lose 433c; the lock forgoes +1.12c a trip (+225c over two days, 54%
  positive), so it costs mean and buys win share. As policies (sim bench, explore Dec 7 / confirm Dec 8): favourite-
  only opens +1.1c, win 73% on Dec 7 but -0.9c, 63% vs 65% on Dec 8; longshot-only -1.1c, 51% on Dec 7; room
  winsloss C1 "no opening quote against z" at |z| >= 1.0 +0.7c / 64% on Dec 7, -0.5c / 62% on Dec 8; z-conditioned
  lock release no effect. Per-trip splits don't carry over to policies (removing a side changes which trades happen),
  and the favourite side's worth changes by day. Bench fix: a config override of a switch that also exists in
  LiveParams (e.g. `reduce_outside_band`) was silently ignored; now applied to both (room winsloss flagged the zero).

- **2026-12-09 · With lock + ramp the sim breaks even because losses are twice the size of wins; a window
  stop-loss makes it worse.** Live posture, Dec 7 to 8, 219 traded windows: won 62%, mean -0.16c; wins avg
  +9.7c, losses -17.7c, and the loss sits in round trips closed after an adverse move (leftover ~0, exit fees
  0.4c). Windows that peaked at |q| >= 2 are 26% of traded and lose 420c; the rest make +385c. A per-window
  stop on marked P&L with a taker close (`stop_loss_c`, sim only) at 10/15/20/30c: -1.6/-2.2/-0.9/-2.4c on
  Dec 7, win share no better: adverse moves come back enough that cutting them books the loss. Dead.
  `scripts/loss_anatomy_20261209.py`, `reports/loss_anatomy_20261209.txt`.
  No averaging down (room losssize C1, `add_gate_loss_c` 2 to 20c, sim): +0.1 to -0.2c, rarely binds. The
  knobs we have move win share, not the mean; the remaining lever for the mean is the model-weight signal
  (live A/B, Dec 9 fast-feed replay tonight).

- **2026-12-09 · Around lock 1c + ramp 8c the sim is flat; the live setting stays.** Wave 6 (283 windows,
  paired vs old live): ramp 10 +0.59c win 63.5%, ramp 12 +0.05c 60.5%, + q_max 1 +0.72c 60.5% (odd 4.7%),
  + inv_gamma 0.05 +0.52c 65.2%, lock 2c +1.12c 61.4%; lock 1 + ramp 8 +1.03c 63.1%. All CIs span 0;
  sim mean sits at ~0c a window, so these knobs move win share, not edge. `reports/consistency_sweep6_20261209.txt`.

- **2026-12-09 · K11 again on a price-improved T-90 flatten (run `20261209T153600Z-2659`, 12:08 PM ET),
  cleared by Claude at 12:13.** Ask 2 @ 0.57 filled at `lastPx` 0.58 (+$0.02), venue commission $0.03
  vs ~$0.05 booked (+$0.02): +$0.04, venue right. Same case as 11:03; the fix (`9f76e15`) only loads at the next start. Auto-release didn't fire within 5 min: the 17:05 settlement
  landed inside the 180 s hold and put the check back to pending, restarting the clock. Slow, not wrong.
  Operating lesson: a Monitor on the events log now alerts on every kill switch.

- **2026-12-09 · Locking in a won window lifts sim win share 49% -> 60% (+22% relative), mean
  unchanged.** Stop quoting a window once flat with its fills up >= 1c (`lock_win_c`, sim and live
  app, off by default). 283 windows Dec 6 to 8, paired vs live: lock 1c +0.14c [-1.84, +2.26], win 60.1%
  (Dec 7 explore 52% -> 62%, Dec 8 confirm 46% -> 57%); 3c 59%, 5c 57%, 10c 53%. With `close_ramp_c` 6:
  win 60.9%, odd-fill share 25.6% -> 8.6%, +0.63c [-1.84, +3.13], but Dec 8 mean -1.5c. No reopening once
  flat late (`lock_flat_after_s` 120/180) is worse (-0.9c). The sim mean is still below 0 (-0.4 to -0.9c),
  so the win-share gain is mostly ending winners early, not more edge. `reports/consistency_sweep4_20261209.txt`.
  Wave 5 (lock 1c + ramp): ramp 4/6/8 all reach win 63.1%; ramp 8 mean +0.01c, +1.03c [-1.57, +3.66]
  vs live, Dec 7 59%/+0.6c, Dec 8 65%/-0.1c; + inv_gamma 0.05 66% but mean -0.44c. **Adopted for both arms
  from the next live start: `lock_win_c = 1`, `close_ramp_c = 8`** (goal: +25% relative win share,
  mean > 0; live is the confirm). The sim takes these from `BacktestConfig`, not `[live]`, so `c_live` in the sweeps stays the old posture. `reports/consistency_sweep5_20261209.txt`.
- **2026-12-09 · Closing-quote concessions are noise in the sim.** `close_inside_c` 1/2/3/5: -0.2/+1.5/-1.5/
  -1.2c vs live (2c is a lone spike); `close_ramp_c` 2/4/6: 0.0/-0.2/+1.0c; inv_gamma 0.05 +0.1c; q_max 1
  +0.2c; fill pause 5/15 s -0.4/-0.8c. None is significant. `reports/consistency_sweep{,2,3}_20261209.txt`.

- **2026-12-09 · Adopted for live (user): band exception + flatten at T-90 in `[live]`; XRP step-inside
  mode built for paper.** `flatten_at_s` (live app: no quotes after T-90, any position closed by the
  FLATTEN path, operator pause state kept) and `step_inside_*` with `[live_step]` / `--step-inside`
  on `pl us-paper`. Tests in `tests/unit/test_live_app.py` (1,044 pass, 72 fault drills). Paper:
  BTC flatten check `20261209T042929Z-63819` (20 min), XRP step-inside `20261209T043251Z-64296`
  (60 min). Alt mode inherits `[live]`, so `[live_step]` turns the band and flatten off for the
  XRP replay posture.

- **2026-12-09 · Band exception + flatten, run inside the sim, confirms the replay.** Taker order walks
  the recorded book with 150 ms latency; 283 windows Dec 6 to 8. Vs live: flatten at T-120 sd
  $0.56 to $0.22, worst -$1.91 to -$1.27, P(window < -$1) 7.4% to 0.7%; T-90 sd $0.25, worst -$1.25,
  0.7%; T-60 sd $0.31, 1.4%. Vs the band exception alone the mean doesn't move (T-120 -0.0c, T-90
  +0.2c [-3.5, +4.0], T-60 -0.2c at fee 0.11); fees ~0.5c a window at 0.11. T-90 gives nearly all
  of T-120's cut. Sim switch `flatten_at_s`; `scripts/flatten_sim.py`.
- **2026-12-09 · Pre-registered rule for the live model-weight A/B (written before any B window
  is read).** Arms: even windows weight 0 (A), odd 0.25 (B), both on the fast-tick nowcast, same
  posture. Read after >= 60 traded windows per arm (several pilots), not before. Keep B only if
  B - A net per window > 0 with the window-bootstrap 95% lower bound > -1c AND B's win share of
  traded windows >= A's. Kill B if B - A <= 0 or its settle markout per contract is worse than A's
  by 1c or more. Peeking before 60 windows changes nothing.
- **2026-12-09 · Taker fills can get price improvement; the app booked the limit (K11, run
  `20261209T153600Z-2659`, 11:03 AM ET).** T-90 flatten bid 0.43 filled at `lastPx` 0.41, venue
  commission $0.02; the app booked 0.43 and a $0.03 fee, so venue cash ran $0.03 ahead and K11
  latched, then auto-released after 180 s (gap under $0.10). Fixed: each execution moves the cash
  model by (limit - lastPx) x qty and trues the exit fee up to `commissionNotionalCollected`,
  frame before or after the fill booking (`_note_executions`, `_true_up_exit_fee`). The ledger
  still records the limit price (dashboard total is venue-anchored). From the next start.
- **2026-12-09 · Pricing 25% off a signal 250 to 350 ms early: +3 to +5c a window in the sim, nil on
  Dec 7; live A/B started.** Our recorded feeds shifted early (paired vs live, 283 windows Dec 6 to
  8): weight 0.25 at 250 ms +3.08c [-0.44, +6.49], at 350 ms +4.94c [+1.59, +8.44]; weight 0 at
  250 ms +1.48c [-1.33, +4.40]. Per day (0.25/350): Dec 6 +13.6c (16 windows), Dec 7 -0.2c, Dec 8
  +9.5c; the lead changes 118 of 140 Dec 7 windows, so the null is real. Win share of traded
  windows 49% to 57 to 60%. The 500/750 ms runs aren't monotone (noise ±3.5c). `[live.ab]
  model_weight = 0.25` (odd windows) from the next live start; paper smoke `20261209T154239Z-3362`
  clean. Real fast-feed replay when Dec 9 Time & Sales lands: `scripts/fastfeed_replay_20261209.py`.
  `scripts/late_signal_sim2_20261209.py`, `reports/late_signal_sim2_20261209.txt`.
- **2026-12-09 · What decides a window's sign in the sim: its round trips, and odd fill counts.** Live
  posture, Dec 7 to 8, 176 traded windows: win 50%, leftover < 0 in only 10% (the T-90 flatten
  works), round trip > 0 in 55%. 1 fill: 0/6 won; 3: 38%; 5: 11% (-25c); even counts 49 to 78%.
  Pre-window features (vol 5/30 min, previous move, prior prints, |mid - 0.5|, hour) predict nothing
  stable across days; a 2c+ spread at T+20 s wins more (rt +9c vs +1c on all 3 days) but is 20 of
  190 windows. `scripts/window_features_20261209.py`, `reports/window_features_20261209.txt`.
- **2026-12-09 · BTC 1h book leading 5m at the hour: no data yet.** 7 clean hour-end pairs on Dec 8,
  6 on Dec 9 (1h mid flat there), none Dec 7. `scripts/room_leadsignal_c4.py`.
- **2026-12-09 · The fast feeds move with the book, not 250 ms after it; still no lead (controls).**
  Shuffled timestamps (feeds shifted 30 to 120 s, 100 reps): at the venue's jumps the real pickup
  (Coinbase Exchange 1.23c, Binance.US 1.14c, nowcast 0.39c) beats the null (95th pct 0.28 to 0.38c),
  p <= 0.02. Picking jumps on each feed instead: around Coinbase Exchange's own jumps the venue has
  0.36c at -250 ms (feed 0.48c) and 3.52c at 0 (feed 3.45c), so they are simultaneous at 100 ms
  resolution; around our old nowcast's jumps the venue is already 1.34c in at -250 ms. The "250 ms
  behind" was partly the venue-picked selection. `scripts/fastfeed_lead_control.py`,
  `reports/fastfeed_lead_control_20261209.txt`.
- **2026-12-09 · Fading unexplained book moves doesn't pay (C5 reopened, dead).** Our 668 live maker
  fills Dec 7 to 9: fills with the fade (sold after an unexplained 1c+ rise, or bought after a fall)
  30 s +0.02c [-1.39, +1.40] (n 302), vs no residual move +0.42c [-1.59, +2.28] (n 270) and against
  the fade +1.45c [-3.21, +5.35] (n 75). Half our fills are already fade-side, so quoting skews
  toward it add nothing; a taker fade can't clear the half-spread plus a 1.8 to 2.75c fee for a
  ~0.8c reversion. `scripts/residual_fade_test.py`, `reports/residual_fade_test_20261209.txt`.
- **2026-12-09 · Fast ticks built into the live nowcast (`fast_nowcast` off / shadow / main).**
  Coinbase Exchange ticker + Binance.US BTC-USD book ticker, each carried onto the median
  nowcast's level by a 60 s log offset, averaged (`strategy/live/fast_ticks.py`). `[live]`
  default "shadow" (logged in the shadow columns, quoting keeps the median); `--fast-nowcast main`
  drives the nowcast and Coinbase spot. Paper smoke `20261209T145538Z-91523` (5 min, main): no
  errors; s_e median 0.81 bp on the fast nowcast vs 0.98 for the median beside it; K3 halts 2.2%
  of rows (live run with the median 3.6%). Too short to judge; the gain at model_weight 0 is
  expected to be small (pulls only, see the crystal-ball sim).
- **2026-12-09 · No US-accessible feed leads the BTC 5m book, but two cut our lag to ~250 ms.**
  One hour, 126 venue jumps of 2c+ (mean 2.65c): at the jump the venue has moved 2.40c; Coinbase
  Exchange ticker 1.23c and Binance.US 1.14c, vs our nowcast 0.39c and Coinbase Advanced Trade
  0.44c; by +250 ms the new feeds hold ~2c. Coinbase Exchange leads Advanced Trade by ~200 ms.
  Offshore venues (Binance, OKX, Bybit, Deribit) left out: their terms restrict the US (user
  decision). `scripts/record_fast_feeds.py`, `scripts/fastfeed_leadlag.py`,
  `reports/fastfeed_leadlag_20261209.txt`.
- **2026-12-09 · A leading signal pays only if quotes centre on it (room infolag2 C3, sim).** 283
  windows, live posture: model_weight 0 / 0.25 / 0.5 with no lead -1.0c / -1.0c / -0.5c a window;
  with outside prices 1 s early +1.0c / +5.7c / +8.5c, i.e. vs live +2.0c [-1.2, +5.2], +6.7c
  [+2.6, +10.9], +9.5c [+3.9, +15.5]; sd $0.28 / $0.28 / $0.43. Pulling quotes on a signal is worth
  little; pricing off it is worth ~7 to 9c a window, if a feed that truly leads the book exists.
  `scripts/room_infolag_c3_sim.py`, `reports/room_infolag_c3_sim.txt`.
- **2026-12-09 · Dashboard total P&L read the ledger's cash sum, which drifts from the venue.**
  Showed +$1.14 since Dec 7; the venue says +$1.32 (35.0036 to 36.3242, no deposits): $0.18 of
  booking errors (today's maker flatten $0.04 among them). Fixed: total = venue balance - first
  ledger balance - later deposits; `ledger_gap` keeps the drift visible (`strategy/live/portfolio.py`).
  Exit fees now follow the venue's `aggressor` flag, with a refund if the frame comes after the
  booking (`strategy/live/app.py` `_note_executions`). Both need a restart to take effect.
- **2026-12-09 · A T-90 flatten can fill as maker, and the ledger then over-books the taker fee
  (K11 halt, run `20261209T132556Z-69838`, 09:23 ET).** Flatten buy 2 @ 0.25 (order `E7G3A7CG15PA`)
  rested 0.7 s and filled with `aggressor: false`, `commissionNotionalCollected` 0.00; the fill
  row booked `liquidity: taker`, `fee_gross_est` 0.04, so venue cash ran +$0.04 vs the ledger and
  K11 latched. Venue was right. Fix: take liquidity and fee from the execution's `aggressor` and
  `commissionNotionalCollected`, not from `exit=true`.
- **2026-12-09 · The book prices spot and the settlement average alike; unexplained moves revert
  (room infolag2 C4, C5).** BTC 5m, fit Dec 7, test Dec 8 (113 windows, 21k seconds): out-of-sample
  R^2 of 1 s mid changes on delta x same-second index change 0.507 vs on the change in p_model 0.504,
  and 0.500 vs 0.495 in the last 95 s, so no gap to trade. The part of 1c+ moves that the index
  doesn't explain reverts: next 30 s -0.77c [-0.97, -0.59] spot-hedged (the explained part -0.36c),
  so it isn't an informed footprint that persists (mostly mid flicker; fading is dead, #24).
  `scripts/room_infolag_c4c5.py`, `reports/room_infolag_c4c5.txt`.
- **2026-12-09 · Brainstorm room drifted and repeated itself; fixed in `run_room.py`.** In the
  info-lag room (`reports/brainstorm_room_infolag_20261209`) no seat named a candidate source venue
  (brief Q1), seats reworded their own ideas (#31/#57, #43/#50) and the researcher reported the fee
  schedule five times. Causes: random stock provocations (incl. "100x the capital") instead of the
  brief, no view of a seat's own history, and a word-order duplicate filter that missed paraphrases
  and skipped the researcher. Now: 75% of creative turns serve the brief's least-covered numbered
  question (messages mark `(Qn)`), each seat and the researcher see their own last messages, and a
  content-word overlap filter drops rewordings (0.4 vs own, 0.5 vs others; tuned on that room).
  Backup `run_room.py.bak_20261209`.
- **2026-12-09 · Crystal ball on our outside prices adds only ~2 to 3c a window (sim).** Live
  posture, spot and index fed 0 / 0.5 / 1 / 1.5 s early, 283 windows: mean -1.0c / +2.3c / +1.0c /
  +1.2c a window; vs no lead +3.4c [+0.2, +6.5] at 0.5 s, +2.0c [-1.1, +5.3] at 1 s, +2.2c
  [-0.7, +5.0] at 1.5 s; sd unchanged ($0.24 to $0.28). Not monotonic, so mostly noise beyond
  "small and positive". Our rules use outside prices only to pull quotes and pause, so this is a
  ceiling for the current rules, not for a strategy built around the signal.
  `scripts/oracle_lead_sim_20261209.py`, `reports/oracle_lead_sim_20261209.txt`.
- **2026-12-09 · Faster orders alone don't pay (sim).** Live posture (band exception, T-90 flatten,
  fee 0.11), order and cancel latency 5 / 50 / 150 ms, 283 windows Dec 6 to 8, books still at our
  recorded receive time: mean -2.3c / -0.9c / -1.0c a window, sd $0.45 / $0.29 / $0.25, fills
  3.86 / 3.45 / 3.45 a window; 5 ms vs 150 ms -1.3c [-6.4, +4.0]. Faster orders only add fills
  that get picked off. `scripts/latency_sim_20261209.py`, `reports/latency_sim_20261209.txt`.
- **2026-12-09 · XRP step-inside paper `20261209T043251Z-64296`: 0 fills on 14 attempts in 60 min, and
  not a fair test.** Both causes add up. The app's gates kept it from quoting ~70% of seconds:
  delta/latency rule 684 s, venue jump pause ~700 s, last seconds 354 s, one-sided book 140 s.
  The replay applies none of these, only a last-60 s cutoff. And the hour was quiet: the r7 rule
  (age 1.5 s, stream prints) on that hour's recorded books gives 4 fills in 11 windows (0.36 a
  window), against 0.86 on Dec 8 and 0.43 on Dec 9 00:00 to 13:00 UTC. Paper therefore expected
  ~0 to 2 fills. Next: a paper run with the gates the replay lacks turned off for `[live_step]`, or a
  longer run. Scratch replay: `/private/tmp/claude-501/s/591208397222/scratchpad/xrp_hour.py`.
- **2026-12-09 · XRP 5m step-inside holds on a third day.** Stale 3c+ spread, one tick inside, Time &
  Sales fills: Dec 6 to 8, 308 windows, 0.71 fills a window, 30 s +2.38c [+1.08, +3.67], settle
  +1.94c [-1.50, +5.37]. The only edge-positive idea at our speed. `scripts/r7_maker_postures.py`.

- **2026-12-09 · Creative round 3 (go after the mean): nothing survives.** Quoting only near 0.50 +3.2c
  [-7.0, +13.5] with wider swings; side vs index-vs-K no gap on 566 live fills (+0.30c vs +0.25c);
  $100 BRTI lines no gap; flattening only in the tails costs ~1c vs flattening everything. The
  synthesizer first failed on a Claude 5-hour limit; rooms now fall back to Codex.
  `reports/brainstorm_room_creative3_20261209_converge/tests.md`.

- **2026-12-09 · Flatten timing: earlier is steadier, later costs money; the session stop stays.**
  Stop and flatten at T-x with one taker order (fee 0.11, at the touch), sim, 283 windows, on top
  of the band rule: T-120 +0.7c [-3.0, +4.6] with sd $0.39 to $0.21 and P(window < -$1) 0.035 to
  0.004; T-90 +0.5c, sd $0.26; T-60 +0.1c, sd $0.31; T-30 -1.6c; T-10 -1.0c [-1.8, -0.4]. 1c of
  slippage costs ~0.4c. Flattening only losing positions cuts less sd and adds nothing. Per day
  at T-60: Dec 7 -1.5c, Dec 8 +2.5c, which is noise. Session stop, rolling 1 to 3 h sessions on the live
  config: windows after a -$3 stop averaged -6.5c to -11.7c (overlapping samples, a few bad
  stretches), so no case to drop it. `scripts/flatten_explore.py`.

- **2026-12-09 · Flattening leftover with one taker order at T-60 is the biggest variance cut yet (sim).**
  On top of the band rule, 283 windows: +0.1c [-2.6, +2.8] a window at fee 0.11 (+0.3c at 0.0695),
  sd $0.39 to $0.31, P(window < -$1) 0.035 to 0.011. It breaks maker-only (a taker exit by choice),
  so it's the user's call. A reprice deadband (theta 3 or 5) fails; the session stop is
  inconclusive (3 of 13 two-hour sessions hit it). `reports/brainstorm_room_creative2_20261209_converge/tests.md`.

- **2026-12-09 · Creative room (outsider personas): new angles, none survived.** Windows are independent
  (lag-1 P&L corr Dec 7 -0.00, Dec 8 -0.01); quarter-hour windows no different (sign flips by
  day); fills after a ≥50% touch-depth drop no worse (pilot 57641: 5 s -0.38c vs -0.88c); a wider
  tail band no gain. Untested leads: round-price taker fade, closing-line value as a fill yardstick,
  steam-move pauses, randomised timing, quiet-market-only quoting.
  `reports/brainstorm_room_creative_20261209_converge/tests.md`.

- **2026-12-09 · WIND DOWN redefined (user): open nothing new, keep reducing an open position with
  maker quotes, close any remainder with one taker order at the window's stop, then stop.** It used
  to stop quoting and hold the position to settlement. `strategy/live/app.py` (`_decide`, the loop's
  wind-down flatten); tests in `tests/unit/test_live_app.py`. The room's Wrap it up works the same
  way: turns in progress finish, nothing new starts.

- **2026-12-09 · A wider reducing quote inside the band (rule-compliant "resting exit") fails.** On
  top of `reduce_outside_band`, Dec 6 to 8 paired vs it: +1c wider +0.9c [-1.5, +3.4] but sd $0.39 to
  $0.45; +2c -0.2c, sd $0.47; +3c -1.0c, sd $0.46; round-trip P&L doesn't rise (+1.1c, +0.6c,
  -0.2c). Fewer exits fill, so more leftover: it gives back the variance cut. Sim switch
  `reduce_wider_c`. Also measured: RFQ events reach us ~20 ms after their venue `createdTime`
  (p10 18, p90 25 ms, 79,877 events).

- **2026-12-09 · RFQ data: no direction signal, possibly an activity signal (7-minute pilot).** After a
  BTC-5m-leg RFQ, the BTC 5m mid moves more than at random times (|move| 7.1c vs 5.0c at 30 s,
  1.72c vs 1.49c at 2 s) but not in the leg's direction (+0.3c at 2 s, reversed by 30 s). Events
  cluster, so no CI yet. A real test needs days of filtered RFQ log run between live runs (a second
  private socket on our key). `scripts/rfq_btc_flow_check.py`, `reports/brainstorm_room_rfq_20261209/tests.md`.

- **2026-12-09 · The band exception trades round-trip edge for leftover: rt +3.5c to +1.4c a window,
  net +2.6c.** It closes trapped positions at worse prices. A losing-side late-open gate barely
  fires (the 180 s ramp already covers it). Next idea worth building: a better price for the
  reducing fills (resting exit at fill ±2c). `reports/brainstorm_room_v2c_20261209/tests.md`.

- **2026-12-09 · reduce-outside-band holds on Dec 8 (out of sample) and is now a live A/B switch.**
  Sim paired vs live, Dec 6 to 8 (283 windows): +2.6c [-1.2, +6.4], sd $0.56 to $0.39, P(window <
  -$1) 0.074 to 0.035; Dec 8 alone sd $0.56 to $0.41, +4.9c [-0.9, +11.0]. Gating it to losing
  positions only, or adding reduce-only quotes to T-5, adds nothing. Built in the live app as
  `reduce_outside_band` (off by default, an AB key; unit tests in `tests/unit/test_live_app.py`);
  `pl us-paper --ab KEY=VALUE` sets a paper-only arm-B override. Paper A/B run
  `20261209T005041Z-18438` started 00:50 UTC. Results: `reports/brainstorm_room_v2b_20261209/tests.md`.

- **2026-12-09 · RFQ is open to our retail key and shows the whole market's RFQs; the crypto
  flow is combos, not single-leg BTC.** Read-only log (`scripts/rfq_passive_log.py`, private
  socket subscribed to SUBSCRIPTION_TYPE_RFQ only): the key was accepted, and RFQs from ~96
  requesters arrived. In 5 min: ~75k RFQs, ~99% multi-leg sports parlays; only 3 single-leg crypto
  RFQs ($500 to $1,700 cash, none traded, probably open RFQs replayed at connect); crypto-only
  combos (BTC/ETH/SOL/XRP Up/Down legs of the same window) ~71 a minute, many 1 contract or a
  few cents, 18 traded (~1,000 contracts). Next: a combo fair value (leg mids plus coin
  correlation) scored against the combo trade prints before any quoting. Quoting RFQs would be
  a third exception to the plan's order (the user asked to try a small sample, Dec 9, if the
  edge is there). Unfiltered, the socket writes ~1 GB an hour.
  **Result (same day, ~15 min of log, stopped on request):** 21 crypto-combo RFQ trades. Against a
  fair value from the legs' book mids (Gaussian copula, rho 0 to 0.8, same answer), the winning
  makers traded at -1.5c a contract qty-weighted (median +0.7c, n 19), before the combo maker
  fee 0.03·C·p(1-p) (~0.75c at p 0.5). These are the prices that won, so we would have to quote at
  least as tight: no edge for us at mid-based fair value. Realised outcomes: only 3 settled, too
  few. Verdict: don't build RFQ quoting on this evidence. Script:
  `scripts/rfq_combo_edge.py`; data `data/us/rfq/`.

- **2026-12-08 · Four more variance ideas fail in the sim; only reduce-outside-band cuts sd
  without costing mean.** Dec 7 paired vs live (140 windows): stop after the first round trip
  -2.2c [-8.6, +3.1] (sd $0.55 to $0.40), no new risk after T-120 s -2.3c [-5.0, +0.2], a 500 ms
  same-side cooldown -2.3c [-5.5, +0.2], and halting after two -5c fills +0.8c [-1.4, +4.1] with a
  worse worst window. Results in `reports/brainstorm_room_v2_20261208/tests.md`.

- **2026-12-08 · Pilot 57641's loss is spread across settlement outcomes, not a few jump fills.**
  From `fills.jsonl` plus the ledger settlements (124 fills, 119 settled, -$1.70): only 1 fill
  followed a 1 s spot move >= 3 bp; the 10 worst fills came in calm spot, had small 1 s / 5 s marks
  and lost at settlement (40% of losing-fill dollars). Reducing and opening fills have the same 1 s
  markout (-0.8c). Fills on quotes under 1 s old settled -5.2c a contract (46) vs +1.5c (73) for
  older ones. Consistent with leftover inventory driving the result. Summary in
  `reports/brainstorm_memory.md` (T3).

- **2026-12-08 · Leftover inventory is ~3/4 of window variance; reduce-outside-band is a risk
  cut, not an edge; fresh quotes, not old ones, get picked off.** On the sweep's per-window data
  (156 windows, live config): leftover 73% of per-window P&L variance (Dec 6 78%, Dec 7 72%),
  round trips +3.4c a window, leftover -3.5c. `reduce_outside_band` paired vs live: mean +0.7c
  [-4.1, +5.5] (Dec 7 -0.2c [-5.2, +4.5]); sd $0.67 to $0.39 (Dec 6), $0.55 to $0.37 (Dec 7);
  worst window better on both days; the sd cut holds without the |q| >= 4 windows. Quote age at
  fill (sim maker fills, window-clustered): 0-1 s -1.7c at 30 s [-3.5, +0.1], 1-5 s +2.0c
  [0.0, +3.9], so a quote-age cap would not help; placing into a moving book might be the issue.
  `BacktestFill.arrive_ms` added for this. Found by the brainstorm rooms
  (`reports/brainstorm_room_*`), tests run by the lead; summary in `reports/brainstorm_memory.md`.
  Minor: the sim prices taker exits at the fallback theta 0.0695 (`backtest/sim.py:1059`), live
  uses the market's 0.11; harmless while exits never fire.

- **2026-12-08 · The moneyness band traps inventory (live A/A `20261208T224118Z-57641`, 23:00
  window, -$1.28).** Short 2 at 0.32/0.35 with 183 s left; Up ran 0.30 to 0.94 in ~90 s. While p
  crossed 0.30..0.70 the band blocked every quote, reducing ones included, so nothing could buy
  the short back; the exit manager did not fire. Under test: `reduce_outside_band` (sim-only
  switch in `backtest/sim.py`, off by default; keeps the reducing side quoting outside the band
  with every other rule applied) in `scripts/sim_sweep_20261208.py` on the recorded Dec 6 and 7
  windows. No live change without the sweep and a council review. Notes:
  `docs/results/live_aa_57641_20261208.md`.

- **2026-12-08 · Council on run `20261208T194235Z-37863` (Claude + agy; codex out of quota): terminal
  inventory first, R1 is wrong for this loss.** (1) Across all 38 live BTC 5m windows with settled
  fills, P&L is +$1.91 spread (marked to mid at the last fill) and -$1.28 inventory carried to
  settlement, per-window sd ~$0.86: no edge or anti-edge shown yet. (2) At that sd the $3 session
  stop ends ~38% of 2 h runs on noise alone (simulated; ~16% if per-window sd falls 40%), so A/B
  arms may not finish until terminal inventory is cut. (3) R1 (`k_side_block`, `app.py:1890`)
  ignores q: in 20:00 the index was above K for every fill, so it would have blocked the
  reducing asks and ended longer. (4) Nothing capped 20:00 at long 3: `l_w_usd` 3 blocks a new bid
  only at x*p >= 2.91 (x = 5 at p = 0.70) and `v_max_usd` 5 binds only near q = 10. The two adding
  bids came at 128 s and 122 s left. (5) Late leaning needs code: `reservation()` takes one
  constant `inv_gamma`, and neither `inv_gamma` nor `v_max_usd` is in `AB_KEYS` (`params.py:318`).
  ~~Proposal (not built)~~ Built (`0b160eb`, `a14e9d6`; not yet run): from `late_inv_start_s` 180
  the terminal-sd budget steps to `late_v_start_usd` $1.50 and falls linearly to
  `late_v_floor_usd` $0.60 at the 60 s stop, through `blocked_sides` (never blocks a reducing
  quote); skew `inv_gamma` x up to 4 (`late_gamma_mult`), also in exits and sim; R1 keeps a
  reducing quote. A linear fall from `v_max_usd` 5 blocked almost nothing (it still allowed ~6
  contracts at 120 s left), hence the start budget. `scripts/r10_late_inventory_replay.py`
  (fills under the 60 s stop dropped from both arms): per-window sd 0.83 to 0.52, P(24 windows
  touch -$3) ~~38%~~ 25% to 8%, mean -1.5c/window [-12, +12]; it cannot replay the skew. The 38%
  above counted fills under 60 s that the current stop already removes. The subagent's worktree
  was cut from `main` (missing `l_w_usd` 3 and the 60 s stop); rebased before merging.
  Council review of the commits (Claude and agy independently, codex later): the 4x late gamma
  also fed `exit_decision` and fired taker exits at q >= 5 that the current calibration never
  fires (q 6, p 0.75, bid 1c under fair: exit all 6). Exits now keep the flat `inv_gamma`
  (`032ae6d`); only quotes ramp. agy also calls the r10 grid choice overfit (36 points on 38
  windows, pooled across `l_w_usd` 5 and trend-guard runs, Gaussian P(touch)): treat
  (180, 1.50, 0.60) as a starting guess; the sd cut holds across start 180-240 and v_start 1.2-2.0.
- **2026-12-08 · Council review of the late ramp (agy, codex, Claude; 3 of 3, one cross round).**
  Agreed and built (`35e14a1`): the 60 s maker cutoff is rechecked in `_place` at send time
  (decisions use the tick's clock, and awaited reconciles/cancels could carry a create past
  it); NaN/inf late params rejected. Agreed, not built: values (180, $1.50, $0.60) are pilot
  settings, not calibrated (only 4 of the 38 replay windows ran with both current limits); sim
  lacks R1, GTD and the 180 s event (fix before an R1 A/B); `--horizon 15m` on BTC inherits the
  ramp. Dropped after both peers objected with evidence (Claude conceded): repricing resting
  reducing quotes on r drift. `_act` cancels before the 1.5 s requote cooldown, so fair jitter
  would leave the reducing side unquoted; the GTD refresh already reprices about every 7 s.
  Open: capping GTD at the cutoff (closes the limiter-wait gap and delayed cancels; short-GTD
  venue behaviour unverified); codex wants a delayed-cancel drill at the 180 s step before live,
  agy says the send-time check is enough. Transcript `~/.claude/council/pair-ladder-14bf0cdd/late-ramp-review.md`.
- **2026-12-08 · Paper K9 false trip: the paper venue rounded positions to six digits.** Paper run
  `20261208T203005Z-46299` latched K9 at 20:32:24 and sat halted 27 of 30 minutes: a fractional
  paper fill (0.0266233 contracts, on a cancel race) put our books at 2.0166233, while
  `PaperClient` wrote `netPositionDecimal` with `:g` ("2.01662"); the 3e-6 gap passed K9's 1e-6
  tolerance. The K9 message printed both sides with `:g`, so it read "venue +2.01662, our books
  +2.01662". Paper-only (the live venue sends exact decimal strings and live fills have been whole
  contracts); fixed in the simulator (`c016a02`, `.15g`), not by loosening K9. The run's one
  window lost $1.32 long 2 into a Down settle; the late lean never ran (halted at 156 s left). 20:00 had
  7 round trips (10 bids, 7 asks), not 8. Transcript:
  `~/.claude/council/pair-ladder-14bf0cdd/run37863-loss.md`.


- **2026-12-08 · Fills are profitable short-term; leftover inventory at the stop decides each window.**
  Run `20261208T194235Z-37863` (25 min, -$0.87): 30 s markout +2.17c [+1.09, +3.25], settlement
  -2.26c. 20:00 made eight round trips and lost on the long 3 still held at the 60 s stop.
  `inv_gamma = 0.02` leans quotes only ~1c at q = 3, too little to flatten before the stop; a
  stronger or time-scaled gamma late in the window is a candidate arm after R1/R2.
  `docs/results/live_aa_37863_20261208.md`.
- **2026-12-08 · First A/A live run lost $4.02 in 8 min; new $3 loss stop (user rule).** Run
  `20261208T174421Z-27707`: one window (17:45) took -$3.59. The bids kept refilling as Up slid
  from 0.90 to 0.82 (5 fills in 40 s, long 5); BTC has no same-side fill pause (`fill_pause_s` 0,
  alt uses 15 s), the inventory skew moved the bid ~1c at q = 5 (`inv_gamma` 0.02 times p(1 - p)
  shrinks at the extremes), and quoting runs to 5 s before close (fills at 24 to 28 s left).
  Candidates, not yet changed: a BTC fill pause, stronger skew near expiry, a later stop. The
  user set a $3 loss stop: `session_stop_usd = 3` (settled P&L; cancels, no flatten) and
  `l_w_usd` 5 to 3, so one window's worst case cannot pass it either.
- **2026-12-08 · User decisions on round 8 plan rules.** W2-4: keep `s_e_max_bp` 0.5 and the
  median nowcast; collect shadow composite logs, then decide on markouts. W7-7: Phase 5's net gate
  restated as a power target (run until the window-clustered interval half-width is at most 0.3c,
  pass if the lower bound is above 0; plan section 12). Kill criterion 8 restated the same way (upper
  bound below 0 once the interval is tight), and `pilot_report.py` P5.net applies the new rule.
- **2026-12-08 · ~~Don't run `pl rate-budget` on a full recorded day: it grew to 85 GB.~~ Fixed:
  the raw scan now streams records (`_stream_raw_ws_records`); Dec 8 then ran in minutes.** It loaded
  the whole day as a list first; with the recorder now on 4 coins x 4 horizons, Dec 8 drove it to 85 GB resident
  and 39 GB of swap on a 24 GB Mac (killed at 32 min). Its cooldown sweep replays Dec 6 books, so it cannot answer W4-5 (ii)
  for today's app directly; its worst-case sweep agrees with the paper check (500 ms: headroom 54 to
  58%, no K8). Dec 8 raw stream: 52 recorder reconnects after 60 s with no frame (watch this).
- **2026-12-08 · A 500 ms requote cooldown fits the 4 req/s budget (paper).** Paper
  `20261208T184424Z-31156` (500 ms) vs `20261208T180604Z-30171` (1500 ms), 8 min each: peak 4 vs 4
  requests in a second, minimum headroom 0.35 vs 0.17, deferred 1 vs 10, no K8 trips, two-sided
  uptime 7.7% vs 5.9%. Light-load test only (~8% quoting). `pl rate-budget` is no use for this: its
  sweep replays Dec 6 books and its Dec 8 raw scan ran over an hour. Value of 500 ms: R2 A/B.
- **2026-12-08 · Replay: a same-side fill pause does not help BTC; a 60 s stop might.** Over 338
  live BTC 5m maker fills (41 windows, `scripts/r9_fill_pause_stop_replay.py`), a 15 s pause
  blocks 39% of fills, which settled no worse than the rest (gain -$0.008 per window
  [-0.15, +0.13]). Stopping 60 s before the close blocks 12 fills (3.5%) that settled -18.5c:
  +$0.05 per window [-0.06, +0.17], +$2.22 total on 4 windows (PLAUSIBLE). `stop_quoting_s`
  5 to 60 for BTC; no fill pause.
- **2026-12-08 · Round 8 vetted item by item and finished (Claude, ~17:30 UTC).** Every audit
  finding and replay verdict is mapped to code and a test in
  `docs/results/round8_implementation_20261208.md`. Built in this pass: K14 counts a position
  carried in by a restart (W5-5); the weighted composite nowcast runs as a shadow beside the
  median (`nowcast_shadow_weights`, R2 weights; decision rows `s_e_comp_bp`,
  `nowcast_resid_comp_bp`), as the replays asked before any live change; `tick_floor_ms` (W4-2)
  and `parallel_sides` (W4-6) built and off, for a later execution arm; the report labels the
  app P&L as realised (W7-3). Still the user's or the plan's call: `s_e_max_bp` (W2-4), cooldown
  500 ms (W4-5 ii, after a rate-budget replay), W7-7 (state P5 as a power target).
- **2026-12-08 · Vol seeding never fired: the freshness limit was below the recorder's flush.**
  `stream-brti` writes every 60 s, so its newest print on disk is 0 to ~65 s old when the app
  starts; `SEED_MAX_AGE_S` was 5 s and refused the seed in paper run `20261208T171044Z-21684`
  (17 s, coverage 0.992). Now 90 s; a short gap only drops a few returns.
- **2026-12-08 · Codex recovered the interrupted round 8 implementation.** Wave 2 had no
  completed regression tests. The own-K helper and K-side parameter were disconnected from
  quoting, the config retained the old trend experiment, startup seeding used a stale read and
  counted duplicate seconds, and no-successor settlement enrollment was incomplete. The K11
  release deferred its cash re-anchor until the following balance read, which could conceal
  a fresh loss. These are under repair before the paper smoke. ~~under repair~~ Done (Claude, ~19:30 UTC): all five checked fixed in code with tests; the one remaining failure was a stale test still expecting fees at 0.0695 instead of the window's feeCoefficient. 971 unit, 72 fault, lint clean. Recorder PID 73670 was verified,
  stopped and replaced at 16:54:54 UTC with sharding and `caffeinate -ims`
  (`data/logs/us_record_20261208T165454Z.log`). Existing `data/live_us` permissions were
  restricted with `chmod -R go-rwx`.
- **2026-12-08 · Replay verdicts returned after Claude's limit.** Keep K3 at 2.0 bp.
  Raising it to 2.5 recovers only 0.38% quote-eligible time and admits one suspected feed
  break. Keep the current median nowcast. Weighted tracking improves at 60 s, but a frozen
  high-weight Crypto.com feed worsens residual exceedances. Shadow evaluation is the next
  research step (`docs/results/round8_replays_20261208.md`).
- **2026-12-08 · PyArrow advisory applicability clarified.** The prior wave-1 note flags
  CVE-2026-25087 against the installed version. The advisory states that its C++ IPC
  pre-buffering API is unavailable through Python bindings, so Python bindings are unaffected.
  Dependency upgrade is maintenance rather than an immediate trading prerequisite.
  [Advisory](https://github.com/advisories/GHSA-rgxp-2hwp-jwgg).


- **2026-12-08 · Round 8 fixes built (wave 1; not yet run live or paper).** App: no fill is booked
  from absence (a missing order is kept 3 s young / 10 s otherwise, then dropped with positions
  forced); old-window orders are reconciled after the roll and late fills reach their settlement;
  WIND DOWN never flattens on any stop; a busted fill can rebook; reads forced only by fills,
  terminal frames or rejects, with a 60 s idle backstop; no re-cancel while a terminal frame stands,
  and a cancel-acked order settles on its terminal frame at once (`cancel_settled`); the kpi window
  row keeps its own A/B arm; no-mid marks are written and counted; two-sided uptime
  (`two_sided_uptime`); band before one-sided in no-quote labels. Report: ledger scoped to the run,
  `blocked_cost` on touch|k0|size 1 only. Security: guard rejects NaN and out-of-range prices,
  preview goes through the guard, only 2xx is success on writes, dashboard frame/CSP headers, note
  required to clear K9, byte token compare, umask 077, websockets logger at WARNING, llama
  subagent jail tightened. Paper charges the market's feeCoefficient. uvloop 0.23.0 and orjson
  3.13.0 pinned (uvloop policy set in `cli.py`), pytest 9.0.3. Left: pyarrow 22.0.0
  CVE-2026-25087 (needs a polars check), `chmod -R go-rwx data/live_us` for existing files.
  955 unit, 72 fault tests pass.
- **2026-12-08 · Decisions after the round 8 audit (user).** (1) Fair value uses our own K (proxy's
  `mean_prints(start - 1)`) when present, else the venue K plus a rolling own-minus-venue offset, so K
  and the close come from the same source (W3-7: venue K + proxy close overstated Up by 1 to 1.5c in
  the last minute). (2) End the trend-guard A/B; next runs: a 2 h A/A, then "no bid when index < K, no
  ask when index > K" on arm B, judged on 5 s markouts (~56 fill windows per arm). (3) The user left
  the relaxations to the lead: K11 auto-releases when |gap| <= $0.10 for `balance_lag_s` (K9 stays
  latched); seed EWMA/HAR from the recorded proxy at start; K3 2.5 bp and the weighted nowcast
  composite are replayed offline first, no live change until a replay supports them.

- **2026-12-08 · WIND DOWN, async post-only rejects, fee and summary fixes built (not yet run live).**
  Dashboard WIND DOWN (`/api/wind-down`): stops quoting, cancels resting quotes, books fills on
  orders in flight, holds any position to settlement, then stops by itself with exit reason
  "wind-down complete (dashboard)" and never flattens (even with `--flatten-on-stop`); RESUME
  cancels it. Same thing we did by hand on run `20261208T150030Z-85164` (pause, wait for the 15:05
  settlement, STOP). Private-frame post-only rejects are now counted once per order and reach
  the breaker (`Risk.on_async_postonly` relabels the create's "ok"); frames that beat the create
  response are held 5 s and replayed. Taker fees use the window's `feeCoefficient` (0.11), and
  `taker_rebate = 0.0` in `config/live_us.toml` until a rebate is seen credited. The summary is
  written in a `finally`. Hot log has `book_age_at_wire_ms`. Left open: `pl us-paper` still charges
  the 0.0695 fallback (`cli.py` passes `api_taker_theta` to `PaperClient`); `_gone` books the whole
  leaves as a fill when no cumQuantity is known at all, which a REJECTED frame without
  cumQuantity would trigger (Dec 8 frames carry cumQuantity 0, so not today). 858 unit, 71 fault
  tests pass; ruff clean.
- **2026-12-08 · Gemini's post-pilot audit: four real bugs, one dangerous fix.** Confirmed: async
  post-only rejections miss the breaker, taker fee 0.0695 vs 0.11, `book_age_at_send_ms` leaves out
  the ~181 ms p50 limiter wait (real book-to-wire about 235 ms), and the summary is lost when
  `_shutdown` gets a `CancelledError`. Also true but minor: `har5` never runs in a 30 min run
  (`HAR_WARMUP_S` 1800), and all 32 Dec 8 `k1_feed` trips were on pinned 0.99/none books.
  Rejected: adding own cancels to `cancelled` (drops the order without reading `cumQuantity`,
  so a fill racing the cancel is lost) and gating requote cancels by `min_requote_ms`.
  `docs/results/gemini_post_pilot_audit_check_20261208.md`.

- **2026-12-08 · Every routine cancel costs about three REST reads, and creates wait on them.** Run
  `20261208T045750Z-77893` (24 min): 526 open-order reads, 294 order lookups (17 were 404s), 206
  positions reads for 197 creates. `_cancel()` doesn't add the id to `cancelled`, so the next
  reconcile looks the order up with `_gone()`. Dropping it sets `rc.changed`, which forces a
  positions read. Creates share the 4 req/s bucket (2.6 tokens needed), so `limiter_wait_ms` was
  p50 182 ms and p95 381 ms against a 63 ms wire ack. `decision_to_send_ms` excludes that wait.
  The venue's private CANCELED frame arrived a median 6 ms after the cancel ack (131 of 147
  cancels), well inside the 1 s forced-reconcile gap. Fix (built 2026-12-08; first live run `20261208T150030Z-85164`: order lookups 336 -> 2,
  positions reads 233 -> 35, limiter wait p50 181 -> 0.3 ms per create):
  a terminal private frame stands in for the lookup, and a dropped order forces a positions read
  only when it booked a fill or nothing explains it (a 404 with no terminal frame: then positions
  are the only check against a fill that raced the cancel). Tests in `test_live_app.py`; see
  `docs/results/gemini_latency_review_assessment_20261208.md`, item 1a.

- **2026-12-08 · A fair value jittering across a risk limit churned quotes.** Run
  `20261208T045750Z-77893`, q = 5: p_fair 0.825 to 0.835 against the $5 window worst case placed and
  cancelled a bid every few hundred ms. Fix: a new quote must clear each limit by 3%
  (`LIMIT_PLACE_MARGIN`); a resting one is held to the limit. Test in `test_live_app.py`.
- **2026-12-08 · A window still open when a run stops never reached the ledger, and the dashboard
  marked it at a stale price.** Run `20261208T033852Z-68280` stopped long 3 in the 04:05 window;
  the venue settled it (Down, $0) after the run, the ledger still held it, and the next run showed
  "unrealized +$1.97". Session P&L also left out positions in ended-but-unsettled windows, so a
  short's $1 margin showed as a loss. Fixed: at start, positions the venue still holds in other
  windows go through the normal settlement; positions only the ledger holds get a ledger-only
  settlement (`settled_carryover`); session P&L marks every open position; settlement lookups
  capped at 3 per pass (12 at once timed out on paper). Paper check cleared 12 stale paper positions.
- **2026-12-08 · When we win: fills with the venue's 60 s trend, not against it.** 126 live maker fills,
  18 windows (`docs/results/win_loss_analysis_20261208.md`): the strongest separator of winners from
  losers at settlement is the 60 s venue trend relative to our side (AUC 0.82 [0.65, 0.96], BH q<0.001,
  both days agree, survives dropping the worst window); index vs K at fill is similar (AUC 0.88) but
  partly mechanical. The Dec 7 "instant fills lose" finding was one window (17:35): refuted. Candidate
  rule: no quote on the side against a 60 s venue trend of 3c+ (+$2.7 [-0.5, +6.2] on these fills;
  overlaps the K-side and spot rules). ~640 fills per group needed to confirm a 5c difference. Also:
  58 of 124 fills had the index on the wrong side of K with model edge +2c but settled -7c (check
  quote timing vs the model); flattened windows are missing from the app's window rows.
  Built Dec 8: the trend guard (`trend_guard_c` 3c over `trend_window_s` 60 s) on A/B arm B (odd
  windows); arm A unchanged. The P3 dead-man A/B (gtd_s 30) it replaced ran Dec 7 to 8 runs.
- **2026-12-08 · The markout breaker was too twitchy and its pause protected nothing.** Calibration
  on complete BTC 5m fills with book/stream sides (14 to 17 open hours; `docs/results/markout_breaker_calibration_20261208.md`):
  after a trip, maker 5 s markouts are no worse than baseline at 0 to 60 min; a 20-fill average
  swings ~1.5c, so -1.0c tripped ~1 per open hour by chance; the 900 s pause cost ~$0.06 per open
  hour. Now -2.0c over 40 fills, 120 s pause (a backstop). Also fixed: taker exits/flattens and marks
  from a book frame older than 2 s no longer feed the breaker. Per-contract (not per-fill) markouts
  were worse 2 to 5 min after a trip: revisit before any size increase.
- **2026-12-08 · ~~Root cause of the 51490 ghosts was REST positions lag~~ Wrong root cause (round 8
  audit W5-1, checked):** order E6FR032G15P2 was booked as an estimated full fill 1.0 s after its
  create because `GET /v1/order` 404'd and the open listing didn't show it yet; the listing showed it
  resting 1 s and 1.8 s later. `_gone` books `o.leaves` when no cumQuantity is known at all. That
  phantom fill caused the K9 and K11 trips. The positions-lag grace below stays (harmless) but did
  not fix the cause. `docs/results/gemini_audit_round8_20261208.md`.
- **2026-12-08 · The REST positions listing can lag a fill by 1.5 s+.** Live run
  `20261208T002653Z-51490`, 00:41:52 UTC: the order record (cumQuantity) and the private POSITION
  frame showed our 0.11 bid filled (+1 -> +2); three positions reads over 1.5 s still said +1, so
  K9 booked a ghost sell, then a ghost buy when the listing caught up, and K11 latched on their
  -$0.05. Fix: a listing that still shows the pre-fill position (or disagrees with a newer private
  POSITION frame that matches our books) is a lag for up to `POS_LAG_GRACE_S` = 10 s, rechecked
  each tick; K9 still latches if it persists. Tests in `test_live_app.py`.
- **2026-12-08 · Our fill model is calibrated on live orders.** Replaying the 404 Dec 7 live quote
  orders: counting half of each unexplained drop in displayed size at our level as queue
  progress gives 70 fills vs 68 real and 30 s markout -2.9c vs -3.5c; prints-only gives 54 (lower
  bound). The displayed queue churns by hundreds of contracts between frames with no prints.
  `docs/results/gate_b_prep_20261208.md`. The alt join-the-touch rule replayed on XRP/ETH 5m
  (Dec 7) loses -1.4 to -2.4c at settlement.
- **2026-12-07 · One window carries the whole live loss.** Of 68 live maker fills, the 17:35 BTC 5m
  window holds 23 and -285c at 30 s (bids at 0.77 to 0.80, a whipsaw; they settled +20 to +23c).
  Without it: 45 fills, 9 windows, +1.3c (bids -1.3c, asks +4.2c). Fills within 0.5 s of placing
  are the bad ones (-10.8c, n = 18, vs -0.7c). So the live numbers are weak evidence either way;
  the case against BTC making rests on the tape studies. `reports/live_fills_20261207.csv`, round 8
  in `docs/results/gemini_review_assessment_20261207.md`.
- **2026-12-07 · Fills booked in one reconcile must net against each other.** Live run
  `20261207T223754Z-40866`: a bid at 0.26 and an ask at 0.30 filled a second apart, both booked
  in one reconcile. `self.q` moved only at its end, so the ask was booked against q = 0 as a new
  short (-0.70) instead of closing the long (+0.30), and K11 latched on +1.00. The venue was right
  to the cent ($34.4736 -> $34.5136); its netting is now confirmed on the wire. Fix: `_q_now()` adds
  fills booked since `self.q` was set; test `test_two_fills_in_one_reconcile_net_against_each_other`;
  the test venue now nets like the real one.
- **2026-12-07 · The ledger must net fills too.** It booked trade cash by intent and paid only the
  net position at settlement, so each netted contract left it $1 low (live ledger: 2 fills, -$2.00,
  17:50 and 22:35 windows). Now `_netted_trade_cash` books by position before the fill; test
  `test_fills_net_against_the_window_position_like_the_venue`. Old rows corrected by one +$2.00
  `adjustment` row (ref `netting_correction:E69W5JC035P2:1+E6DZJX5015P5:1`); ~5c ledger-vs-venue gap left, unexplained.
- **2026-12-07 · Fat tails don't show in settled windows: keep Phi.** A Student-t link
  p = F_t(z / c; nu) against Phi(c z), leave-one-day-out on 54,307 samples (4,293 BTC 5m windows,
  Nov 21 to Dec 6): t-link 0.00013 nats better, 95% window-clustered interval [-0.00043,
  +0.00010]; fitted nu ~13 (10.6 to 18.3 across folds). Gemini's round 6 Student-t correction
  is not supported. Side finding: the best normal scale is c = 1.06 (z slightly too wide, live
  p slightly too flat), worth ~0.0002 nats; not applied. `scripts/fit_t_link.py`, `model/t_link.py`

- **2026-12-07 · Run-level intervals are now cluster-t, not a pairs bootstrap** (`kpi.ratio_ci`,
  `census.stats.cluster_t_ratio`; round 6). With 3 to 15 windows the bootstrap under-covered
  (3 windows of +1, +2, +3 gave about [+1, +3] against the t interval [-0.5, +4.5]). Reports
  mark fewer than 10 windows as descriptive. `pilot_report.py`'s P5.net gate reads the lower
  bound, so small runs now fail it more often (intended). A Webb wild bootstrap was added too
  but is not wider than the pairs bootstrap here; the t interval is the one to use.

- **2026-12-07 · Spot propagation now shifts in z, not logit** (round 6 math audit, checked): on a
  probit model the logit shift over-amplified moves whenever the model sat further in the tail
  than the mid (mid 0.90, model 0.995, a 0.3 z move: 0.796 vs 0.837). Also from round 6: our
  run-level intervals from a pairs cluster bootstrap over 3 to 15 windows were too narrow (use a
  cluster t or wild bootstrap; treat under 10 windows as descriptive); exits and skew should use
  gamma p(1 - p) per the plan, not h. Verdicts in `docs/results/gemini_review_assessment_20261207.md`.

- **2026-12-07 · Alt paper hour, corrected: per contract and with honest intervals it is
  inconclusive, not "negative on all three".** The entry below averaged markouts per fill; some
  paper fills were fractional. Per contract, with a cluster-t 95% interval over 7 to 8 windows
  (descriptive only): 30 s markout XRP -6.1c [-17.8, +5.7], ETH -2.0c [-7.5, +3.6], SOL +1.3c
  [-5.2, +7.7]; settlement XRP -6.6c, ETH -6.9c, SOL -2.3c (intervals ±15 to 30c). Leaning
  negative on XRP and ETH, nothing for SOL. The decision against a live alt test on this design
  still stands on the mechanism (we fill behind the fast maker), not on these numbers.
- ~~**2026-12-07 · Alt paper hour (clean, 20:57 to 21:57 UTC): negative on all three, even on paper**~~
  (`scripts/alt_fingerprints.py`; paper is optimistic). XRP 14 fills: 5 s -1.5c, 30 s -4.3c,
  settle -3.5c/ct, -$0.73. ETH 17: +0.1c, -1.9c, -7.9c/ct, -$0.99. SOL 15: -1.9c, -5.2c,
  -10.9c/ct, -$0.28. 57 to 76% of fills within 2 s of placement. Small samples (30 s sd ~5c,
  so roughly ±2.5c), but every coin is negative at 30 s and at settlement, and XRP and SOL
  fail Gemini's 5 s kill rule outright. The stream screen's +1 to +2c belongs to the maker at
  the front (one ~20-contract maker repricing with spot); a joiner behind it fills when prints
  exceed the queue ahead, i.e. on the bigger, informed trades, the same pattern as BTC. No live
  alt test on this design.
- **2026-12-07 · Stream subscriptions piled up until the venue stopped sending frames.** The app
  subscribed every window's book and trades and never unsubscribed. In the hour-long alt paper
  runs (`20261207T195506Z-27624` and two others) the count reached 12 per connection by 20:20
  UTC; from then on every connection stalled 60 s after connecting while the recorder (same key)
  kept receiving. Only the first ~25 minutes counted. Fixed: ended windows are unsubscribed 120 s
  after their end. It would have broken any live run longer than ~25 minutes; Dec 7 BTC runs
  were 18 minutes or less. Paper reruns started 20:57 UTC (`20261207T205726Z-32338` XRP,
  `...205728Z-32352` ETH, `...205730Z-32366` SOL).
- **2026-12-07 · First alt paper read (19:55 to 20:20 only, too few fills to judge):** XRP 9
  fills, 5 s markout +1.2c, 30 s -0.2c; ETH 8, +2.1c, +2.2c; SOL 7, -1.9c, -3.9c. 75 to 100% of
  fills came within 2 s of placement (Gemini's sniping fingerprint, though paper fills on prints
  at our price may inflate it). Quoting time 8 to 19% of decisions. `scripts/alt_fingerprints.py`

- **2026-12-07 · Alt books move several cents a second; BTC-style jump pauses fire nonstop.** On
  XRP/ETH/SOL 5m in band, a 2c move within 300 ms is 15% of frames, the median 10 s mid range
  ~10c (p99 6c and ~40c). One maker quotes ~20 contracts a level and reprices with spot; 0.5-
  contract dust sometimes sets the touch. Gemini's 2c/8c pauses held the first paper runs
  ~always; reset to 6c/300 ms and 40c/10 s.
- **2026-12-07 · Alt mode built (user-approved ETH/SOL/XRP 5m test, paper first, $10 cap).**
  `pl us-paper|us-live --asset xrp|eth|sol`: `[live_alt]` on top of `[live]`, the coin's
  Coinbase ticker as the index feed (`strategy/live/spot_feed.py`; heartbeats keep a quiet coin
  fresh; residuals zero so K3 cannot trip; K match off: Coinbase K is within ~1.4 bp of the
  venue's on XRP), join the touch (h = 1 tick), out of the last 60 s, 15 s same-side pause
  after a fill, 15 s both-sides pause after a 2c/300 ms venue jump or an 8c/10 s range, q_max 5.
  Guard allows the alt prefixes. BTC params unchanged. Not built: Crypto.com alt books, the
  BTC-jump cross trigger, a per-contract skew.

- **2026-12-07 · The venue's lead is real but smaller than first measured; our median nowcast is
  slow.** Receive lag is small (Coinbase 9 ms p50, Polymarket books 45 ms p50) and the lead
  survives on exchange time. But the Coinbase ticker updates only on trades (~140 ms) and BIP
  every ~500 ms, and the 7-exchange median lags its fastest member. Share of a 2.35c venue jump
  shown at t0 by each exchange's own book mid: Crypto.com 55%, Coinbase 36%, Gemini 31%, Kraken
  23%, Bitstamp 20%, Bullish 12%. At -100 ms the best is 22%: no free feed we have can beat our
  ~65 ms cancel to a venue jump. `docs/results/gemini_review_assessment_20261207.md` round 4
- **2026-12-07 · Touch makers earn ~+1 to +2c against stream-visible flow on every 5m product, and
  hold it at 30 s** (screen, not a gate: `scripts/stream_maker_screen.py`, stream prints with
  taker sides, books era Dec 6 18:50 to Dec 7 ~19:30, ~138 windows per 5m product; markouts on
  the book mid, window-clustered). 30 s markout: BTC 5m +1.11c [+0.48, +1.82], ETH 5m +1.21c
  [+0.07, +2.44], XRP 5m +1.69c [+0.12, +3.15], SOL 5m +2.05c [-0.04, +4.49]; ETH 15m -0.57c.
  The stream misses 45 to 85% of alt volume (likely the informed fills), so this overstates the
  edge. Reading: the edge belongs to whoever sits at the front of the touch; on BTC that is never
  us (we rest 2 to 3 ticks back and fill on informed moves), on the thin alt books it could be.
  The exact-sides census (`pl us-census --sides exact`, Dec 6 evening): XRP 5m +3.3c [-1.8,
  +8.3], ETH 5m -1.7c [-7.1, +4.2], ETH 15m -6.8c [-14.6, +3.5].
- **2026-12-07 · Alt census first look is inconclusive** (Dec 6 18:50 to 24:00 only, books
  recorded; `reports/census_*_dec6_7.json`): target band ETH 5m -0.95c [-5.0, +2.5], ETH 15m
  -3.96c [-8.8, +0.3] (30 s markout -4.0c [-7.0, -1.1]), XRP 5m +1.68c [-2.0, +5.4]. The tick
  rule still sided 32 to 57% of contracts at 56 to 70% accuracy; per Gemini round 5 the decision
  waits for ~5 days of books with quote-rule and stream sides only. Coinbase ETH/SOL/XRP-USD
  added to `[signals]` (recorder restart needed).
- **2026-12-07 · ETH, SOL and XRP books are thin and wide, with flow.** In band: median spread 2c,
  2 to 12 contracts at the touch, 180 to 1,000 contracts printed per window (BTC 5m: 1c, ~81 at
  the touch, ~22,000 per window). A 1-contract maker could sit at the front there. Edge unknown
  until the E2 census runs on them. BTC 5m itself is less saturated than assumed (touch open
  52% of in-band time).
- **2026-12-07 · No venue-only reversion; a lagged-mid fair value helps only through spot.** A
  complementary filter (fair follows the nowcast at once, the venue mid with tau = 2 to 4 s)
  beats today's tau = 0 by ~2% MSE on the spot-hedged mid 30 s ahead, but only with a 3c clamp,
  and a venue-only EWMA is worse at every tau. Small refinement, not a priority.
  `docs/results/leadlag_fair_filter_20261207.md`
- **2026-12-07 · Polymarket's BTC 5m book leads all our feeds by ~0.5 to 1.5 s.** Around 683 venue
  mid jumps of 2c+ within 300 ms (71 clean windows, `analytics/leadlag.py`,
  `reports/leadlag_20261207.json`): at the jump our feeds show ~23% of it; the 20 ms nowcast,
  Coinbase spot and the BIP future reach the full 2.35c within 1 to 2 s (nowcast 2.30c at
  +2 s). "Spot-flat" jumps (n = 93) are the same: feeds reach 60 to 75% within 1 s, then venue
  and spot drift back together. So venue-only moves are moves we see late, not overshoots, and
  the overshoot idea is dropped. Our spot-cancel-first protection cannot lead the venue. The
  model's delta converts spot moves to the venue's size almost exactly (a check on delta).
- **2026-12-07 · Next two tape studies, decidable on today's 169 windows** (Gemini round 3,
  vetted in `docs/results/gemini_review_assessment_20261207.md`): (A) does Polymarket's mid lead
  our fast feeds (nowcast, Coinbase spot, BIP) around 2c jumps? If our feeds catch up after the
  jump, venue-only moves are a blind spot, not overshoots. (B) Does a fair value that follows
  spot at once but the venue mid with time constant tau (complementary filter; today's
  propagation is tau = 0) predict the spot-hedged mid 30 s ahead better than tau = 0? The
  Keep/Pull deep-arrival rule waits for ~1,000 windows.
- **2026-12-07 · Our keep rule makes us flee on a drift; we only fill on jumps.** A bid at
  floor(r - h) is cancelled once r comes within h/2 of it, and with `model_weight = 0` r follows
  the venue mid, so we leave venue-only overshoots (the fills we want) as fast as spot-driven
  moves. Candidate: keep through venue-only moves, cancel at once on spot-driven ones (to test
  on tape). From Gemini round 2, checked in `keep_resting`;
  `docs/results/gemini_review_assessment_20261207.md`
- **2026-12-07 · US books cover only 169 BTC 5m windows so far** (recorded since Dec 6). Any
  tape study of resting depth has that much data until the recorder runs longer; the 4,000+
  windows are settled records and Time & Sales without books.
- **2026-12-07 · Our quotes rest 2 to 3 ticks behind the touch, not at it.** On a 1c-spread
  book r is at mid and h is ~2 to 3c, so `floor(r - h)` is 2 to 3 ticks back (decision rows,
  runs 3 and 4). The "~450 ahead" is the size at our own level. Fills come when the market
  travels 2 to 3c to us. `docs/results/gemini_review_assessment_20261207.md`
- **2026-12-07 · A third of our cancels were the moneyness band toggling** ("outside moneyness
  band": 10 of 47 cancels in run 3, 23 of 65 in run 4). 15 of 19 band exits in runs 2 to 4 were
  back to quoting within 10 s. Two causes: a float bug (`abs(0.70 - 0.5)` is
  0.19999999999999996, so a 0.70 mid was outside the 0.20 edge while 0.30 was inside) and no
  hysteresis. Fixed: the band test rounds, and resting quotes stay until 0.18..0.42
  (`band_hysteresis = 0.02`); new quotes still need 0.20..0.40.
- **2026-12-07 · Paper order ids collided across runs.** They restarted at `paper-1` each run,
  and the paper ledger persists, so a fill matching an earlier run's id was refused
  ("recorded with other terms") and left unbooked (runs `20261207T160827Z-7706` and
  `20261207T164228Z-13124`). Ids now carry a per-session tag. Still open: the paper ledger
  holds positions in old windows that never settled there (`start_position_mismatch` at start).
- **2026-12-07 · Decision rows show the book and our orders after acting, not the decision's
  inputs** (`_write_decision` reads `self.books` and `self.orders` at write time, and rows are
  deduplicated by signature). A band exit logged with an in-band mid is usually a whipsaw
  between the decision and the write (paper run `20261207T165150Z-14580`: fair 0.33 at the
  decision, venue logged 0.29/0.30). Don't infer decision inputs from `venue` or `own`.
- **2026-12-07 · Band fix checked on paper** (`20261207T165150Z-14580`, 4 min): no ledger errors,
  7 fills booked; remaining band cancels were genuine moves beyond the 2c margin.
- **2026-12-07 · K7 now times the venue only.** Its old timer started before the rate limiter
  released the request (253 ms p95 vs ~68 ms on the wire). The client records each request's
  wire time; the limiter wait is logged as `wait_ms`.

- **2026-12-07 · First live flatten worked:** FLATTEN under the K11 halt closed a short at 1c in
  under a second (run 4). The halt's per-tick cancel-all would have killed a flatten order
  that did not fill at once; exits now get `exit_cancel_after_s` before a halt cancels them.
- **2026-12-07 · Adverse selection shows in the 16:20 window of run 4:** in a falling market we
  bought at 69c, sold at 23c, bought at 19c, sold at 14c (-51c before the short). 5 s
  markout over the run -4.6c per contract. Too few fills to conclude; the main thing to watch.

- **2026-12-07 · Paper smoke runs catch what unit fakes miss.** The 4-minute paper run with
  `--flatten-on-stop` (`20261207T160030Z-6669`) showed booked fills being re-reported as
  `late_fill` (the dropped record kept stale leaves; deduplicated by fill id, so no double
  count). Fixed with a regression test. Run a short paper session after every change to the
  order path.

- **2026-12-07 · Stops and halts leave positions open to settle; the operator can flatten.**
  Halts never trade (K9, stale book and rate limits are when the position or book is in
  doubt). Dashboard FLATTEN and `--flatten-on-stop` (Ctrl-C, STOP, duration; never the kill
  file or a crash) send one taker order at the touch after a fresh reconcile, and refuse
  otherwise.
- **2026-12-07 · K7 may be counting our own rate-limiter wait** as venue latency (it read 253 ms
  p95 while the venue answered in ~68 ms). To check.
- **2026-12-07 · With the rate fixes, quotes live ~2.5 s and the account ran at 0.55 req/s
  average, 2.4 req/s peak minute,** no 429s (run 3).

- **2026-12-07 · Every request we trigger multiplies.** Before the fix, each place/cancel cycle
  cost 7 to 9 requests because cancel acks and private frames forced a full reconcile almost
  every tick. Forced reconciles are now spaced to one a second (`force_reconcile_min_s`),
  except unknown creates, failed cancels and private frames showing a fill.
- **2026-12-07 · Fair value is pinned to the venue mid** (`model_weight = 0`), so it moves ~1c
  whenever anyone pennies the touch. That drives requotes through the wrong-side-of-r rule
  even with `theta = 1.5`. Open question whether to smooth it.
- **2026-12-07 · Paper fills are optimistic:** 20 fills in 10 min on paper against 0 in live
  run 2 at similar quoting. Treat paper fill counts as an upper bound.
- **2026-12-07 · Venue startup checks block the loop for ~6 s,** which trips the tick watchdog
  once at startup with nothing resting. Expected.

## Operations

- **2026-12-09 11:35 PM ET · Live event logs are `data/live_us/live/events_YYYY-MM-DD.jsonl` (UTC date, with dashes).**
  A monitor on `events_20261210.jsonl` (the overnight goal's spelling) watched a file that never exists, silently.
  Add `No such file` to every monitor filter so a wrong path speaks up.

**Background recorders (live register; update on every start, stop or crash).** Three run
detached (parent PID 1, under `caffeinate -ims`), independent of any Claude session. Check:
`ps -eo pid,lstart,command | grep -E "pl (us-record|stream-brti|record-signals)" | grep .venv`, and
the newest file under each data dir should be under ~1 minute old (logs print warnings only, so
a quiet log is normal). Stop with `kill <pid>` (SIGTERM flushes); ask the user first.

| Recorder | PID | Since | Writes | Log | Used by |
|---|---|---|---|---|---|
| `pl us-record -v` | 72466 | Dec 10 03:19 UTC (audit fixes: SIGTERM flush, trade dedupe) | `data/us/` (raw_ws, prints, books, settled; 4.5 GB) | `data/logs/us_record_20261210T0318Z.log` | census, E2/E3, replays, side inference |
| `pl stream-brti --nowcast-ms 20 -v` | 72433 | Dec 10 03:18 UTC (audit fixes: SIGTERM flush, `avail_ms`) | `data/index/btc-usd/` (232 MB) | `data/logs/stream_brti_20261210T0318Z.log` | live app vol seeding, K/proxy checks, E5 |
| `pl record-signals -v` | 72441 | Dec 10 03:18 UTC (audit fixes: SIGTERM flush) | `data/signals/` (203 MB) | `data/logs/signals_20261210T0318Z.log` | E7 toxicity, trend studies |

Restarted 2026-12-10 03:18 UTC with the user's approval (SIGTERM, 2 to 5 s stops; gap under 1 min); all three wrote within 2 minutes after. Earlier: checked 2026-12-09 13:23 UTC: all three wrote within the last minute (a network blip at 13:22 UTC caused handshake timeouts; they recovered). (The PIDs' `lstart` reads
Dec 7 23:29 local for the last two, i.e. 04:29 UTC Dec 8.)

- **2026-12-07 · Detached recorders ignore Ctrl-C (SIGINT).** Started with `nohup bash -c ... &`,
  they inherit SIGINT as ignored, and `us-record` has no SIGTERM handler, so a stop loses up to
  `flush_s` (300 s) of parsed tables; raw frames lose at most 15 s and are the source of truth.
  Add a SIGTERM flush before the next planned restart.
- **2026-12-07 · chrony with default polling let the clock drift ~10 ms in an hour.** Default
  maxpoll 10 (1024 s); the selected Apple source went 64 min without a sample while `chronyc
  tracking` still read 0.0005 ms. Five NTP servers agreed on -8 to -10 ms; K12 held the first
  XRP paper run all along. Fixed in `ops/chrony/chrony.conf` (minpoll 4, maxpoll 6); reinstall
  with `sudo bash ops/chrony/install.sh`, then `sudo chronyc makestep`. Don't trust
  `chronyc tracking` alone: compare with `sntp time.apple.com`.

- **2026-12-07 · Most of our ack latency is behind Cloudflare, not our line.** Ping to the edge
  (EWR) 9 ms, TCP connect 12 ms, an unauthenticated 401 answered at ~58 ms. A VPS near the
  venue saves maybe 10 to 25 ms of ~65, not the 2 to 3× an external review suggested; measure
  from a VM before deciding.

- **2026-12-07 · chrony now disciplines the clock** (`ops/chrony/`, launchd daemon at boot,
  macOS network time off). First reading: 0.0002 ms from NTP, Apple's server within 1.4 ms.
  Gotcha: macOS wipes `/var/run` at boot, so the daemon creates `/var/run/chrony` before
  starting chronyd. Before this, the Mac drifted 5 to 7 ms and needed `sudo sntp -sS` before
  each run (K12 halts at 5 ms; `sntp` readings carry 6 to 10 ms of error).
- **2026-12-07 · After each run, `uv run python scripts/collect_run.py`** gathers the run's
  rows, ledger and report into `data/live_us/runs/<env>/<run>/`.
- **2026-12-07 · The kill file stops a run cleanly** (`touch data/live_us/KILL`) and must be
  removed before the next start.
- **2026-12-08 · Peer agents from Claude Code: the user-level `council` skill**
  (`~/.claude/skills/council/`, script `scripts/ask_peer.py --to codex|agy|council`). The old
  `gemini` CLI is dead ("no longer supported", moved to Antigravity); `agy` works headless
  (`-p`, `--output-format json`, `--conversation ID` resumes). Headless agy auto-denies any tool
  without an allow-rule and then returns an empty reply, so the skill grants `read_file(<repo>)`
  plus read-only commands in plan mode. Checked: it found all 7 callers of `reconstruct` and
  cited `Guard` at `risk/guard.py:59` correctly. Codex runs read-only; untested end to end
  because the ChatGPT quota was exhausted on Dec 8 until 16:41 ET. `--tier` pins matched
  intelligence (top = codex high, AA index 55, + agy XHigh, 54); `--cross` makes each peer
  critique the other. Transcripts in `~/.claude/council/pair-ladder-*/`.

## Open questions

- **2026-12-08 · Correction (external review): the "skip 25%" comparison below was not like for like.**
  The test cutoff was frozen at the training quantile, so the logistic skipped 33.5% of test fills and
  the trend 23.3%. At an exact 25% skip per block the scorers are within ~0.2c of each other
  (logistic +2.1c, index-vs-K +2.0c, trend +1.9c per fill, intervals overlapping). Re-check its
  table before relying on it. Also: the trend guard is blind for the first 60 s of each window
  (no history yet); window 05:10 lost -$0.74 there. Add a shorter early trend to the challengers.
- **2026-12-08 · A fill-outcome model beats the trend rule only marginally, and not on our fills.**
  840k BTC 5m maker fills with book/stream sides (Dec 6 to 7), walk-forward 3 h blocks
  (`docs/results/fill_outcome_model_20261208.md`): skipping the worst 25% of fills by a logistic
  model gains +3.5c per fill [0.8, 6.2] vs +1.7c [0.0, 3.4] for the trend guard; the logistic beats
  the trend in 4 of 6 blocks; boosted trees no better. Most stable input: index vs K in z units, then
  30/60 s trend. On our 76 in-band live fills the trend guard does not help (-2.0c, wide) while
  index-vs-K (+3.6c) and a favourite-side price rule (+4.0c [1.0, 6.9]) do; our longshot-side fills
  averaged -4.5c, favourite-side +4.3c. Decision: keep the trend guard A/B, retest logistic,
  index-vs-K and a favourite-side quote filter after 3 to 5 more days of books.
- **2026-12-08 · Tail taking in the $0.00-fee band: FAIL on calibration.** (`docs/results/tail_taker_test_20261208.md`.)
  A 1-contract taker fee is $0.00 for p <= 0.078 or >= 0.922 (1 contract at 0.93 to 0.95, 7 at 0.99). On
  3,132 walk-forward BTC 5m windows, calibrated win rates are below the price for 0.93 to 0.99
  ([0.93, 0.97): 0.947 [0.934, 0.959]); only the >= 0.99 bins clear it (0.998), and with our proxy
  error the lower bound drops to 0.989, under break-even; a p >= 0.995 side still loses 0.16 to 0.39%
  of windows. The book replay (30 fills, 0 losses, +5.3c) is too thin: one loss costs ~95c.
  Bugs found: `analytics/tape.py::_model_grid` uses the nowcast with no staleness limit (feed gaps
  give z of -37); blend_fit's index reconstruction is two-sided (0.46 bp per print optimistic vs a
  causal one); live feed gaps Dec 6 19:00 to 22:00 and sparse proxy Dec 7 06:00 to 14:00.
  Fixed Dec 8: `Series.asof(max_age_ms=)` and a 2 s nowcast limit in `_model_grid`; `fit-blend`
  causal by default (`causal_prints`, `--two-sided` keeps the old way); -$0.05 K9-ghost correction booked.
- **2026-12-08 · Smarter-not-faster research (round 9): the literature agrees passive 5m making
  cannot be rescued at our speed; the one no-new-data idea is calibrated taking in the $0.00-fee
  tails in the last 60 s** (Beta / Venn-Abers calibration, 65 ms fill replay; a taker strategy, needs
  the user to allow it). 13 of 15 citations verified; 4 misattributed details. Round 9 in
  `docs/results/gemini_review_assessment_20261207.md`.
- **2026-12-08 · "When (not) to quote" classifier: no out-of-sample signal yet.** Offline on BTC 5m
  (225 windows Dec 6 to 7, join-the-touch candidates every second, calibrated half-credit fills,
  walk-forward 2 h blocks; `docs/results/quote_filter_test_20261208.md`): a logistic filter cuts the
  loss per window mostly by quoting 85% less (kept placements still -0.21c); a boosted model,
  "best moments" (top 10/25%) and stepping inside all show no ranking out of sample. Caveat: the
  simulated candidates lose only -0.84c per fill vs -3.35c live and do not reproduce the live
  instant-fill loss (-10.8c), because live quotes rest behind the touch and are placed while the
  book moves. Retest on candidates that copy the live placement rule before ruling it out.
- **2026-12-08 · Is BTC 5m maker edge better 04:00 to 08:00 UTC?** Time-of-day census
  (`scripts/time_of_day_edge.py`, `reports/time_of_day_edge.json`, Nov 22 to Dec 7, matches
  `pl us-census` exactly): BTC 5m hour matters (joint p 0.008, BH q 0.027) and 04-08 UTC is +0.74c
  [+0.37, +1.11] in both weeks, ~4.7M contracts a day; but sides are ~all tick rule and the joint
  test fails without them (p 0.65, week 2 only). No reliable hour pattern on btc-15m, eth-5m or
  any 1h product (xrp-1h significant but driven by thin-book outliers). Recheck with quote-rule
  sides once books cover a few weeks; no scheduling until then.
- **2026-12-08 · Answered: not reliably.** Out of sample (Nov 8 to 21) ETH 1h -0.2c, XRP 1h +5.8c
  [-1.2, +13.5], SOL 1h +4.5c; XRP rests on a few large fills (top 1% = 62% of P&L, one 175-lot burst
  at 0.50 on Dec 4). Only a broad ~+2c alt-1h maker pattern survives, on tick-rule sides. 1h plan
  closed. `docs/results/conclusion_20261208.md` addendum.
- **2026-12-07 · Do XRP and ETH 1h makers really earn?** Tick-rule census, Nov 22 to Dec 6 (~358
  windows each): all makers at resolution XRP 1h +2.84c [+1.18, +4.81], ETH 1h +1.06c [+0.33,
  +1.75], SOL and BTC 1h flat; 30 s markouts flat everywhere, so the edge is at settlement.
  Sides are 100% tick rule (77% right on 5m). Check with quote-rule sides once a few days of 1h
  books exist, then replay our own quotes. `docs/results/census_1h_20261207.md`.
- **2026-12-07 · Three small leads from Gemini round 7, all unproven.** (1) Buy the decided side at
  0.99 in the last 30 s when the model says p > 0.996: fee $0.00 at 1 to 7 contracts, +1.0c a
  contract, 0 losses in 130 of 135 BTC 5m windows (`scripts/r7_tail_taker.py`); break-even loss
  rate is 1%, so calibrate the tail on ~4,000 settled windows first; it is a taker trade. (2) RFQ
  quotes: 400 req/s on the Retail API (docs), unexplored for crypto. (3) Re-test alt making in
  week 1 of January 2027, when takers lose the 70% rebate. ~~Hourly/daily crypto ladders are preprod
  only per the docs, none in production on Dec 7.~~ Wrong: they are in production (see venue notes).
- **2026-12-08 · Update: it holds on complete fills for Dec 6 to 7.** Time & Sales replay (166 XRP 5m
  windows): age 1.5 s 30 s +2.29c [+0.52, +4.06], 0.71 fills a window; age 3 s +2.96c [+0.85, +5.07],
  0.48; settlement inconclusive (+1.4 to +7.6c, intervals cross 0). SOL 5m/15m, XRP 15m, ETH 5m
  still around 0 or negative. Needs 3+ days before a paper run.
- **2026-12-07 · Does "step inside a stale 3c+ spread" on XRP 5m hold on complete fills?** Replay on
  stream prints: 30 s markout +3.7c [+1.3, +6.0], 0.44 fills a window, 74 fills, 68 of them Dec 7;
  stream misses 45 to 85% of alt volume and this is one of ~24 variants. Check on Time & Sales:
  `pl us-tns --day 2026-12-07`, then `scripts/r7_maker_postures.py --prints tns`; pass = 30 s lower
  bound > +0.3c and 0.5+ fills a window over 3+ days. Everything else in Gemini round 7 failed
  or is already queued (round 7 table in `docs/results/gemini_review_assessment_20261207.md`).
- Cloudflare limit window and scope (per key or per IP); does `us-record` on the same IP
  count against it?
- ~~Post-only reject text (none seen yet) and whether `postonly_reject_re` matches it.~~ Answered
  2026-12-08: it comes on the private WebSocket, not as HTTP 4xx (see the venue section).
- Why other makers improve on us so fast, and whether resting behind the touch still fills.
