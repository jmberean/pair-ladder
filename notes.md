# Notes: what we've learned

A running record of things learned along the way: venue behaviour seen on the wire,
gotchas, operating lessons and decisions. Newest first within each section, each with a
date and a pointer to the evidence. When an entry turns out wrong, strike it through and
say what replaced it. Longer write-ups live in `docs/results/`; the plan's status table
tracks state, this file tracks knowledge.

## Current performance and KPIs

Updated after every run from its `report.txt` (`scripts/collect_run.py`). The first table is
the running total for live; the run tables keep one row per run, newest first. Gate
thresholds are in `scripts/pilot_report.py`; at pilot sizes most read `insufficient-n`.

**Live totals (as of 2026-12-07, 2 runs):** 82 quotes placed, 0 fills, 0 contracts, P&L
$0.00, cash $35.0036, 1 window settled with quotes resting, 0 rejects, 0 post-only rejects,
0 position mismatches. Code for the next run: `theta 1.5`, `chase_touch = false`,
`min_requote_ms 1500`, `force_reconcile_min_s 1.0`, 4 req/s cap.

| Run (live) | Code | Min | Placed | Fills | Uptime | Quote life p50 | Ack p50/p95 ms | Req/s | P&L | Stop |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T151459Z-356` | `4d97414` | 3.6 | 82 | 0 | 14% | 0.33 s | 75 / 110 | 2.4 avg, 5.7 peak 60 s | $0.00 | kill file (429s, K7/K8) |
| `20261207T151029Z-99286` | `de5d114` | 1.4 | 0 | 0 | 0% | - | 73 / 95 (checks) | - | $0.00 | Ctrl-C (GTD check bug) |

| Run (paper) | Code | Min | Placed | Fills | Uptime | Quote life p50 | 5 s markout c | Net c/contract | P&L | Note |
|---|---|---|---|---|---|---|---|---|---|---|
| `20261207T152043Z-1421` | `f620d03` | 10 | 166 | 20 (19 ct) | 29% | 1.06 s | +2.2 [1.9, 2.6] | +2.9 [1.2, 5.9] | +$0.55 app | 2 windows; paper fills optimistic |

## Polymarket US venue (seen on the wire)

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

- **2026-12-07 · Kill switch 12 (5 ms clock) needs a fresh clock.** The Mac drifts 5 to 7 ms;
  `sudo sntp -sS time.apple.com` before a run brings it to ~1.5 ms. `sntp` readings carry
  6 to 10 ms of error on their own.
- **2026-12-07 · After each run, `uv run python scripts/collect_run.py`** gathers the run's
  rows, ledger and report into `data/live_us/runs/<env>/<run>/`.
- **2026-12-07 · The kill file stops a run cleanly** (`touch data/live_us/KILL`) and must be
  removed before the next start.

## Open questions

- Cloudflare limit window and scope (per key or per IP); does `us-record` on the same IP
  count against it?
- Post-only reject text (none seen yet) and whether `postonly_reject_re` matches it.
- Sign of `netPositionDecimal` for a short (no short held yet).
- Why other makers improve on us so fast, and whether resting behind the touch still fills.
