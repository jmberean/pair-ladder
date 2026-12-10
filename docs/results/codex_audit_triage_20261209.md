# Codex full audit (Dec 9) — triage

Source: Codex read-only audit of HEAD 31b5fb8 (`~/Documents/Codex/2026-12-09/.../pair-ladder-audit.md`), 38 findings.
Each critical finding was checked against the code before fixing. Status as of 10:00 PM ET Dec 9.

## Fixed (commits on `feat/consistency-research`, tests added; live from the next app start)

| # | Finding | Fix |
|---|---|---|
| 1 | Timed T-90 flatten and wind-down flatten could send a taker order under a halt | Automatic flattens wait while any halt is up (except "next window not listed", which is about the next window); not marked done, so they retry if the halt clears. Operator FLATTEN unchanged. Test: K11 latched at T-89 → no taker; released → one taker. |
| 2 | Kill file appearing while a create waits on the limiter didn't stop it | `UsClient.create` rechecks `guard.killed()` after the semaphore and limiter waits; raises `SendAborted` and releases the reservation; nothing reaches the wire. Test with a mock transport. |
| 5 | Guard position cap ignored resting and pending orders | Cap counts same-side resting (from sync) and pending orders as filled; reducing orders still allowed. Tests. |
| 6 | A GTD refusal mid-decision let the second side go out as GTC | Send-time maker fence: no maker without verified GTD when `require_gtd`. |
| 7 | PAUSE / STOP / halts during an awaited tick could still send a maker | Same fence: stop_request, manual pause, any halt. |
| 8 | 2xx create with JSON but no order id treated as success | `OrderStateUnknown` (reconcile first). Real responses carry a top-level `id` (0 `placed_without_id` in live logs). |
| 9 | Maker send cutoff 60 s while quoting stops at T-90 | Send-time cutoff = max(stop_quoting_s, flatten_at_s). |
| 11 | Two order-sending processes would each have a $10 guard | flock on `data/live_us/live/.account.lock` in `us-live`, `us-maker`, `us-probe`; cross-process test. |
| 30 | Profit lock could reopen after a cancel-race fill | Lock latches per window; holding after it, only the reducing side quotes. |
| 10, 32 | Reduce-only gates could keep or post a quote larger than the position (crossing flat); a fractional position got no reducing maker in wind-down | Reduce-only decisions (band exception, wind-down, latched lock) size the closing quote to |q| and cancel any resting quote larger than the position. Test. |
| 17 | A refused automatic flatten used its one attempt | Refusals (they send nothing) retry, spaced 1 s. Over-cap positions still refused by the guard (open). |
| 7 (pause) | PAUSE pressed during an awaited flatten was overwritten when the old pause state was restored | The operator's PAUSE time is recorded and survives the restore. |
| 20 | K14 window-loss check didn't include the order about to be sent | The send-time fence adds the order's worst-case cost to the window's and refuses above `l_w_usd`. Test. |
| 38 | 60 prints equal to K summed in floats gave -1.2e-10 and resolved Down | Known prints summed with `math.fsum` before K comes off; a sub-cent gap is a tie (Up). Test. |
| 21 | A constituent socket that stays up but stops sending depth was stamped fresh | `LiveBook.depth_t` set only by `set()`/`replace()`; the snapshot's retrieval time is when depth last changed, so the 10 s rule (5.1) ages it out. Live app from the next start; the `stream-brti` recorder only when restarted (ask first). Test. |
| 18 | A failed reconcile held quotes for one tick (timestamps had advanced) | The hold persists until a complete reconcile succeeds, with a forced retry. Test reproduces the one-tick release on the old code. |
| 35 | A dashboard render error could leave halt banners stale | Halt banners and resets render first, each panel isolated; a halt outranks pause in the status pill. Live now (page read per load). |

## Second wave (Dec 9, 9:30-10:00 PM ET; two agents, reviewed by the lead; tests in `tests/unit/test_audit_*.py`)

| # | Fix |
|---|---|
| 16 | `_reconciling` flag: a terminal private frame during a reconcile is booked by the reconcile's own lookup, once. |
| 15 | A listing showing more open than booked is read through the order lookup, never a bust on its own; a bust reverses every booked partial leg (`_fill_legs`). |
| 3, 4 | Tracked orders missing from the listing keep their reservation in `Guard.sync`; debits booked but not yet in the balance count in `loss_used`. |
| 13 | Executions on early frames (replay) and on dropped orders are booked. |
| 14 (fee) | Venue commission trues up the fee only once it covers every booked contract. |
| 12 | Accepted gaps (inside the tolerance and W2-11 auto-releases) accumulate; past `k11_residual_usd` (25c) K11 latches and stays latched until an operator resync. The agent's first version used the 2c tolerance as the limit, which routine cent rounding would trip; the lead changed it. |
| 19 | Windows holding a position carried from an earlier run stay out of session P&L (`session_pnl_excluded`). |
| 31 | Flatten-on-stop gives its exit `exit_cancel_after_s` to fill before the cancel-all; the result records the remainder. |
| 17 | An over-size flatten goes out in pieces of at most `max_order_contracts`, reconciling between pieces. |
| 33 | No tick, minimum size or fee default: a market missing one is not quoted. Sub-cent ticks go on the wire with three decimals. All 427 recorded live market docs pass. |
| (found) | `ORDER_STATE_PARTIALLY_FILLED` (2,195 times in live raw logs) matched the "FILLED" suffix and was treated as terminal: partly filled orders were dropped from tracking. Now tracked. |
| 22 | Windows whose warm-up reaches the two-sided Dec 6 index span are dropped (4 windows). |
| 23 | Sim flatten: limit at the touch, sent after cancel acks, waits for a usable book, one commission per order. |
| 24 | Maker fills draw down the print's volume; queue shrink after the same millisecond's prints. |
| 25 | Bench base config: live cadence on, queue credit off. |
| 26 | `k_stamp_delay_s` and `k_match_veto` (off by default). |
| 27 | Index rebuild: valid rows only, no forward fill, gaps masked, published at `avail_ms` (new column; recorders need a restart to write it). |
| 28, 29 | Promotion needs explore and confirm; win share on both-traded windows; variant mean must be > 0. |
| 36 | `stream-brti` and `record-signals` flush on SIGTERM (running processes still on the old code). |
| 37 | Trade dedupe on (slug, trade_id) in the recorder and loaders; book gap per window reported. |

Effect on the band test (holdout spec, before -> after): explore +4.1c -> +4.6c paired; confirm +1.7c -> +3.2c
paired [+0.8, +5.9], but base confirm mean -1.5c -> -3.2c a window and the band's own mean -0.03c, so it fails
the new mean > 0 rule. It stays a live A/B.

## Still open

- #14 (ledger): price improvement is in the cash model but the ledger and session P&L use the limit price; needs a
  per-execution ledger correction.
- K14 day loss ignores unposted debits (the guard counts them).
- #28 (rest): freeze the bench spec and dataset ids; a fresh holdout day.
- #34 same-host dashboard access.
- `index/recorder.py` (record-brti, not running) lacks the SIGTERM flush.
