# Codex full audit (Dec 9) — triage

Source: Codex read-only audit of HEAD 31b5fb8 (`~/Documents/Codex/2026-12-09/.../pair-ladder-audit.md`), 38 findings.
Each critical finding was checked against the code before fixing. Status as of 8:45 PM ET Dec 9.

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

## Open, in priority order (next)

Live money/safety:
- #3, #4: guard exposure can undercount when the open-order list lags a new order, or cash lags a fill (cents over $10 at most at our size; real but small). Carry reservations across snapshots by order id; reserve unposted debits.
- #16: a terminal private frame during reconcile can book a fill twice (K9 + ghost). Serialize or version the delta.
- #15: stale open-order snapshot can be read as a bust. Require explicit bust evidence.
- #13, #14: execution economics on early / late private frames and ledger corrections for price improvement and partial commissions (cash model is right; ledger and session P&L can be off by cents).
- #17 (rest): a confirmed position above the max order size is offered as one over-cap order and refused; split or surface it.
- #12: K11 can absorb small unexplained changes (8c auto-anchor; sub-2c drift). Accumulate unexplained residuals.
- #19: restart with a carried position can book fictitious session profit. Import a starting basis.
- #31: flatten-on-stop cancels its exit at once (no grace for a resting remainder).

Research validity (sim/bench):
- #22: Dec 6 reconstructed index is two-sided (affects Dec 6 and warm-up overlap only).
- #23: sim T-90 flatten walks through the live limit and rounds fees per level.
- #24: sim maker fills can exceed the aggressor's printed size.
- #25: operational parity (`live_cadence`, no queue credit) should be the bench default for ship decisions; K, session stop and guard not simulated.
- #26: sim has K from second 0 (live waits for the venue stamp).
- #27: null proxy rows hide index gaps; forward fill publishes stale prices as fresh.
- #28, #29: bench gates: explore must gate promotion; win share on common windows; mean > 0 for PASS. (We already judge on mean and tail; to encode.)

Lower: #33 tick/fee fallback and sub-cent ticks, #34 same-host dashboard access, #36 SIGTERM flush for `stream-brti` / `record-signals`, #37 duplicate parsed frames and internal book gaps.
