# Pre-pilot pre-flight, Dec 7, 2026: three paper runs on live books

Code after the pre-pilot audit (`7cb8738`), run as `pl us-paper --duration 900` on live
Polymarket US BTC 5m books. No order reached the venue. Reports:
`reports/pilot_paper_<run>.txt` and `.json`.

## Pre-flight checklist (runbook)

| Item | Result |
|---|---|
| `pl check-docs` | OK, no page differs from the approved baseline |
| `pl us-check` | $35.0036 buying power ($10 of it a bonus hold), no positions, no open orders |
| Clock | 1 to 3 ms against time.apple.com at the check; drifted 5 to 7 ms for ~10 min during run 2 (see below) |
| Kill file | `data/live_us/KILL` left by the Dec 6 run (stopped cleanly, 0 orders) removed |
| Recorder | `pl us-record` already running since Dec 6 22:07 UTC |
| Config | `require_gtd = true`, `short_price_convention = "unverified"`, `balance_reserves_classify = true`, macro dates through Feb 2027, `max_loss_usd = 10` |

## Bugs found and fixed (`d797935`)

1. **K was never stamped, so the live app could never quote.** The venue sends `priceToBeat`
   as a money object, `{"value": "46616.35", "currency": "USD"}`. The app called `float()`
   on it. It now parses it as the recorder does. The test fakes sent a bare number, which is why
   the suite missed it. They now use the wire shape (the drills fail without the fix).
2. **`pl us-paper` crashed at start**: no `-v` flag, which `main()` reads. A test now checks every
   subcommand.
3. **Every fill pulled every quote.** A fill-triggered reconcile takes about 1 s (a re-read by
   design). That was over `tick_stall_s = 1.0`, so the tick watchdog cancelled all after each
   fill (6 of 7 watchdog events in run 2). `tick_stall_s` is now 4.0. It must exceed
   `reconcile_deadline_s` (3.0), which already caps a blocking read, and params enforce that.

## Run 3 (fixed code, `20261207T144313Z-96030`)

- 0 errors, 0 crash events, 0 unknown order states, 0 stage errors.
- Watchdog: 1, the 7 s good-till-date check at startup (nothing resting). No longer after fills.
- 355 placed, 14 fills (13.8 contracts), 1 post-only reject (paper's simulated text; the regex matches).
- Good-till-date check passed (expired 0.51 s after its time). Reserves classifier: does not
  reserve (paper venue; the live venue is still VERIFY).
- K vs venue K: 0.39 bp mean (n 2). Close average vs next K sd 0.34 bp.
- Quoting 131 s of 897 (14.6%). Not quoting: moneyness band 309 s, one-sided book 114 s,
  stale venue book 99 s, nowcast rules 116 s (K3 halt 58 s plus the late-zone rule 57 s).
- App vs ledger P&L gap $0.54. That is the open position at stop: the run ended mid-window. This
  is the audit section 7 caveat, not a booking error.

## Open for the pilot

- **Kill switch 12 at 5 ms.** In run 2 the Mac clock drifted 5 to 7 ms for about 10 minutes, so
  #12 held quoting for 608 of 893 s (by design; auto-recovers). Each `sntp` reading carries
  6 to 10 ms of error. Options are the operator's: run with the plan's 5 ms and accept the
  pauses, step the clock before a run (`sudo sntp -sS time.apple.com`), or revisit the limit.
- **Nowcast residual sd** was 0.79 to 0.87 bp p50 in-process, above the B4 0.5 bp line, and
  K3 (2 bp) tripped repeatedly. It costs uptime, not money.
- Section 6 VERIFY items of the audit still settle only on the live wire.
