# Notes: what we've learned

A running record of things learned along the way: venue behaviour seen on the wire,
gotchas, operating lessons and decisions. Newest first within each section, each with a
date and a pointer to the evidence. When an entry turns out wrong, strike it through and
say what replaced it. Longer write-ups live in `docs/results/`; the plan's status table
tracks state, this file tracks knowledge.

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
2. Small fixes queued (none started): K7 should time the venue only, not our rate-limiter wait
   (it read 253 ms p95 while the venue answered in ~68 ms); the dashboard's old "Session P&L"
   marks a position with no mid at 0 (use the Portfolio strip's marking); K3 trips several times
   a run (in-process nowcast residual 0.8 to 0.9 bp vs 0.67 bp in research): find out why.
3. Decision for the operator: raise K12 from 5 ms to ~20 ms (plan parameter; acks are ~65 ms).
4. An external LLM review prompt is in `docs/prompts/pair_ladder_review_prompt.md` (the user is
   sending it). Weigh its suggestions against the 1-hour run before changing strategy settings.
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

**Live totals (as of 2026-12-07, 4 runs):** 196 quotes placed, 12 fills (incl. 1 recovered by
K9 and 1 operator flatten), P&L -$0.18, cash $34.8236, 0 rejects, 0 post-only rejects, 0 429s
since the rate fix. Halts: K9 once (cancel-all bug, fixed), K11 once (short margin, fixed).

| Run (live) | Code | Min | Placed | Fills | Uptime | Quote life p50 | Ack p50/p95 ms | Req/s | P&L | Stop |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T161708Z-8647` | `748c565` | 7.6 | 66 | 7 (incl. flatten) | 15% | 1.0 s | 63 / 85 | 1.1 avg, 2.7 peak 60 s | -$0.19 | Ctrl-C; K11 latched 16:22 (short margin) |
| `20261207T153637Z-2854` | `8066cdb` | 15 | 48 | 4 + 1 ghost | 9% | 2.5 s | 71 / 92 | 0.55 avg, 2.4 peak 60 s | +$0.01 | duration; K9 latched 15:46:51 |
| `20261207T151459Z-356` | `4d97414` | 3.6 | 82 | 0 | 14% | 0.33 s | 75 / 110 | 2.4 avg, 5.7 peak 60 s | $0.00 | kill file (429s, K7/K8) |
| `20261207T151029Z-99286` | `de5d114` | 1.4 | 0 | 0 | 0% | - | 73 / 95 (checks) | - | $0.00 | Ctrl-C (GTD check bug) |

| Run (paper) | Code | Min | Placed | Fills | Uptime | Quote life p50 | 5 s markout c | Net c/contract | P&L | Note |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T160827Z-7706` | `5bc99f8` | 4 | 6 | 2 | - | - | - | - | - | smoke: clean, flat at stop |
| `20261207T160030Z-6669` | `1310211` | 4 | - | 2 | - | - | - | - | - | smoke: spurious late_fill (fixed) |
| `20261207T152043Z-1421` | `f620d03` | 10 | 166 | 20 (19 ct) | 29% | 1.06 s | +2.2 [1.9, 2.6] | +2.9 [1.2, 5.9] | +$0.55 app | 2 windows; paper fills optimistic |

## Polymarket US venue (seen on the wire)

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

## Our app (lessons from runs)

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

- **2026-12-07 · chrony now disciplines the clock** (`ops/chrony/`, launchd daemon at boot,
  macOS network time off). First reading: 0.0002 ms from NTP, Apple's server within 1.4 ms.
  Gotcha: macOS wipes `/var/run` at boot, so the daemon creates `/var/run/chrony` before
  starting chronyd. Before this, the Mac drifted 5 to 7 ms and needed `sudo sntp -sS` before
  each run (K12 halts at 5 ms; `sntp` readings carry 6 to 10 ms of error).
- **2026-12-07 · After each run, `uv run python scripts/collect_run.py`** gathers the run's
  rows, ledger and report into `data/live_us/runs/<env>/<run>/`.
- **2026-12-07 · The kill file stops a run cleanly** (`touch data/live_us/KILL`) and must be
  removed before the next start.

## Open questions

- Cloudflare limit window and scope (per key or per IP); does `us-record` on the same IP
  count against it?
- Post-only reject text (none seen yet) and whether `postonly_reject_re` matches it.
- Why other makers improve on us so fast, and whether resting behind the touch still fills.
