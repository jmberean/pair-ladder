# Assessment of Gemini's Dec 7-8 latency and logic review (2026-12-08)

Gemini read the Dec 7-8 live logs and `strategy/live/` and proposed four fixes. Each claim was
checked against the code in the working tree and the raw logs of run `20261208T045750Z-77893`.
Every number it quotes reproduces. Two of its fixes are sound, one is not, one is already done, and
two items are harmless or need the replay.

## 1. Rate-limiter delay from reconcile churn: real, and worse than stated

Verified counts for 77893 (24 min, from `raw/venue_2026-12-08.jsonl`): 526 `GET /v1/orders/open`,
294 `GET /v1/order/{id}` (17 of them 404), 206 `GET /v1/portfolio/positions`, 88 balances, against
197 creates and 181 cancels. Limiter `deferred` = 820 (summary).

Mechanism confirmed in `strategy/live/app.py`: `_cancel()` sets `o.cancel_acked` and
`_force_reconcile` but does not add the id to `self.cancelled`. The next `_recon_read` misses it in
the open listing, calls `_gone()` (one `GET /v1/order/{id}`), `_gone()` drops it, and
`oid not in self.orders` sets `rc.changed`, which forces a positions read (and the balance read
follows). So every routine cancel costs roughly three reads on the same 4 req/s bucket as creates.
The bucket holds 4 tokens with 1.6 reserved for cancels, so a create needs 2.6 and a single
reconcile burst empties it.

Correction to Gemini's reading: `decision_to_send_ms` is stamped before `c.create()`, so it does
not include the limiter. The limiter wait is logged separately as `limiter_wait_ms`: p50 182 ms,
p95 381 ms, p99 423 ms (wire ack p50 63 ms). The real decision-to-wire delay is the sum, so the
self-inflicted delay is larger than the 240 ms p95 Gemini attributes to it.

Fix 1a (accept, with one change): after a cancel ack, take the private frame's cumQuantity when
one shows a terminal state and skip the lookup. Set `rc.changed` from a dropped order only when
`got != 0`, except on the `_gone()` path where neither the lookup nor a private frame gave a
cumQuantity (a 404 with nothing on the private feed): there the positions read is the only check
against a fill that raced the cancel, so keep it. Moving cancel-acked ids into `cancelled` alone
would skip that race check.

Built 2026-12-08: `on_private_frame` keeps each order's terminal state and cumQuantity
(`_priv_final`); `_gone()` uses it instead of the lookup and reports whether a cumQuantity was
known (from the record or a terminal frame; an earlier NEW frame's 0 does not count). In
`_recon_read`, a drop sets `rc.changed` only on a fill or when nothing was known. In 77893, 131 of
147 cancels had a CANCELED frame a median 6 ms after the ack, so most lookups and most of the
~180 extra positions reads go away. Five tests in `tests/unit/test_live_app.py`. Check on the
next run: `limiter_wait_ms`, the limiter's `deferred` count, and the order-lookup and positions
counts in the raw venue log.

Fix 1b (already done): the `l_w_usd` boundary churn is fixed in the working tree
(`LIMIT_PLACE_MARGIN = 0.03` in `strategy/live/risk.py`, test in `test_live_app.py`, notes entry
2026-12-08).

Fix 1c (reject as written): 43 of 125 requote cancels came under 1 s after placement (verified).
But a requote cancel fires when `keep_resting` fails: the quote is no longer safe against `r ± h/2`
or fair moved more than `theta * h`. Holding those for 1.5 s is exactly the run-through exposure
Gemini's own item 4 wants less of. The only cancel safe to hold is one that is still safe but has
fallen off the touch, and `chase_touch = false` already keeps those. The cost of the cooldown is
the empty side after a necessary cancel. If that matters, shorten `min_requote_ms` once 1a has
freed the bucket, instead of holding stale quotes.

## 2. Nowcast `s_e` above 0.5 bp most of the time: true, the fix is wrong

Verified: `s_e_bp` p50 0.586, p95 0.720, at or above 0.5 for 78.1% of decisions; k3_nowcast tripped
4 times. This matches the E5 doc (median-of-mids against the full proxy has a 0.5-0.85 bp floor).

Two errors in the proposed fix. First, 0.261 bp in `docs/results/e5_proxy_nowcast.md` is the full
KDE proxy against official BRTI, not a nowcast's error against the proxy. The live `s_e` is the
fast nowcast's error predicting the next proxy print, so "switch IndexFeed to the 0.261 bp
nowcast" doesn't hold together. The E5 doc's option (b), a fast depth-weighted composite, is the
real alternative and is untested. Second, the widening `|delta| * s_e` is section 7.3 working as
designed: fair value really is uncertain by that much. Raising `s_e_max_bp` to 0.85-1.0 removes a
correct uncertainty term to recover a little spread. Gemini itself says the late near-50c block it
drives saved money on shadow fills. Leave `s_e_max_bp` at 0.5. If anything, try option (b) offline
against the recorded proxy.

## 3. k1_feed trips on decided books: true, and nearly free

Verified: all 6 "venue book 1.0 s old" trips came on one-sided 0.99/None or None/0.01 books, where
we never quote. The 7th trip (05:20:00, "no venue book") was the window roll. Its 5 s
`feed_reset_s` lockout runs 2 s past `[live]` `min_seconds_after_open = 3`, so the whole cost is
about 2 s at the open of one window, a stretch item 4 suggests not quoting anyway. The change also
weakens a kill switch. Not worth doing now; it can be folded into item 4 if the open guard goes to
15-20 s, which would make it moot.

## 4. Window-timing blind spots and run-through fills: replay, not code

Samples are tiny: n = 4 fills at 0-20 s, n = 7 at 240-300 s, all from two windows. The trend guard
that returns None in the first 60 s is only on A/B arm B (`[live.ab] trend_guard_c = 3`). The
run-through split (98 fills after mid moved past us, 100 before) is ordinary adverse selection for
a maker, and tightening `safe` trades fill count for markout. All three (`min_seconds_after_open`
15-20, `stop_quoting_s` 30-60, a tighter `safe`) belong in the 3-5 day replay as challengers, as
Gemini says.

## Minor

`f_exit = 0` is expected under the $10 guard. The stale ~01:45 banner Gemini mentions is the
"Conclusion" heading in `notes.md`. It is dated, not stale; the 05:20 Status block above it is
current.
