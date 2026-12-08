# Check of Gemini's post-pilot deep audit (Dec 8, 2026)

Source: `gemini_resp.md` (summary) and `docs/results/post_pilot_deep_audit_20261208.md` (full).
Each claim below was checked against the code and the raw live logs, not the report.
Its sub-agents hit a quota error, so the lead model did the whole audit itself.

## Confirmed: fix

| # | Claim | Evidence | Fix |
|---|---|---|---|
| 1 | Post-only rejections arrive asynchronously and bypass the post-only breaker | Dec 8 raw private log: 34 `ORDER_STATE_REJECTED` frames with "Order may participate but not initiate"; 0 `postonly_reject` events on Dec 7 or 8. `_place` counts post-only rejections only on an HTTP 4xx (`strategy/live/app.py` `_is_postonly_reject`). `on_private_frame` ignores frames for ids not yet in `self.orders`, so a reject that beats the create response is lost and later costs an `order/{id}` lookup | Buffer private frames for unknown ids for a few seconds and apply them when the create returns; route a REJECTED frame with the post-only text through `stats["postonly_rejected"]` and `Risk.on_order(..., postonly=True)` |
| 2 | The taker fee is 0.11, not 0.0695 | Dec 7 17:47 flatten (2 contracts at 0.62, aggressor): `commissionNotionalCollected` $0.0500. 0.11 x 2 x 0.62 x 0.38 = 0.0518, which rounds to $0.05; 0.0695 gives $0.03. The app prices exits and books fees with `api_taker_theta` (app.py around lines 924, 1102, 1658) | Use the window's `fee_coefficient` and settle the docs' VERIFY item (`docs/mvp_live_us.md`). Whether the 70% rebate is credited later is still unseen, so don't book it at the fill. **Knock-on:** the tail-taker test's $0.00-fee band (p <= 0.078) assumed 0.0695; at 0.11 the band is p <= 0.048 or >= 0.952 |
| 3 | `book_age_at_send_ms` hides the rate-limiter wait | `send_t` is stamped before `c.create`, which queues on the 4 req/s limiter. Dec 8 hot log (1,033 orders): limiter wait p50 181 ms, p95 381 ms; wire p50 64 ms; logged book age at send p50 54 ms. Real book-to-wire time is about 235 ms p50 | Mostly obsolete: with the reconcile fix, run `20261208T150030Z-85164` had a limiter wait p50 of 0.3 ms. Still worth logging the wire-send time so a queue can't hide again |
| 4 | Reads use most of the 4 req/s budget | Run 81211: 1,717 requests, of which 597 `orders/open`, 336 `order/{id}`, 233 positions and 116 balances (75% reads) against 208 creates and 196 cancels | Already known and partly fixed (notes.md, Dec 8: a terminal private frame stands in for the lookup, and positions are read only on a fill or an unexplained drop). Its first live run (`20261208T150030Z-85164`) cut order lookups 336 -> 2 and positions reads 233 -> 35 (81211 vs 85164); `orders/open` at 267 for 161 creates is what's left. The proposed fix is wrong (item A below). Item 1 also removes lookups |
| 5 | `har5` never runs live | `HAR_WARMUP_S = 1800` and `min_span = 1795 s` (`strategy/live/index_feed.py`); every run so far is 30 min or less | Seed HAR from recorded index history at start, or accept that live runs use the EWMA |
| 6 | `k1_feed` trips are on pinned books | All 32 Dec 8 trips: book was 0.99/none or none/0.01 (no quoting there anyway), 4 at the roll | Low priority: exempt pinned one-sided books from the 1 s staleness rule |
| 7 | The run lost its summary on shutdown | 15 manifests vs 13 summaries (one is the running run). `_shutdown` catches `Exception`, not `CancelledError` | Write the summary in a `finally` |
| 8 | Lint fails | 9 ruff errors, all in `ops/watch/watch_live.py` and `watch_rate.py` | Trivial |

## Rejected or changed

- **A. "Add `self.cancelled.add(oid)` in `_cancel()`."** Unsafe. An id in `cancelled` is dropped at the next reconcile without reading its `cumQuantity` (app.py `_recon_read`). Single cancels go through `_gone` on purpose: a cancel ack does not mean nothing filled (Dec 7 live run 3: fills just before the cancel landed). This fix would lose those fills. Item 4 lists the safe alternatives.
- **B. "Gate requote cancels by `min_requote_ms`."** A requote cancel happens because `keep_resting` judged the order mispriced against fair. Leaving it up is the adverse-selection risk the cooldown must not create. The real cost, being off the book while the replacement waits out the cooldown, is a parameter question for replay, not a gate on cancels.
- **C. "Raise `inv_gamma`, set `exit_min_qty = 3`."** Parameter ideas; replay first (Track B), and with the 0.11 fee.

## Statistical claims (not re-derived)

The "directional windfall" reading fits the data we hold. Dec 7 to 8 fills at px >= 0.70 sit in 22 windows (133 fills), and the settle-markout headline is dominated by them, while 5 s markouts are about zero. Settlement P&L from a few trending sessions is not evidence of edge, and that matches the existing notes. The 17-day FLB grid (FLB concentrated at t_left <= 60 s) and the matched-skip ranking (`idx_k_z + trend60_al` ahead of `logit_win`) are plausible but were not recomputed here; treat them as leads.
